-- init-db.sql: privileged bootstrap for Butlers runtime + migration ACLs
--
-- Run this script as a cluster superuser against the target
-- application database before the first Alembic run. It is safe to re-run.
--
-- Usage:
--   psql -h <host> -U postgres -d butlers -f scripts/init-db.sql
--
-- Override the migration/runtime user (defaults to "butlers"):
--   PGOPTIONS="-c butlers.connecting_user=myappuser" \
--     psql -h <host> -U postgres -d butlers -f scripts/init-db.sql
--
-- What this script does:
--   1. Installs required extensions.
--   2. Creates managed schemas and runtime roles if missing.
--   3. Grants role membership so the migration/runtime user can SET ROLE.
--   4. Grants database/schema ACLs to runtime roles.
--   5. Grants schema CREATE/USAGE to the migration/runtime user so Alembic can
--      create objects while ownership stays with the object creator.
--   6. Configures ALTER DEFAULT PRIVILEGES FOR ROLE <migration user> so
--      future Alembic-created objects inherit the runtime ACLs immediately.
--
-- Design tradeoff:
--   To avoid a second privileged "grant repair" step after Alembic runs, this
--   bootstrap grants DML on public-schema tables created by the migration user
--   to all runtime roles. That is broader than the older targeted public-table
--   grants, but it keeps the operational model to a single privileged entrypoint.
--
-- Important ownership note:
--   Database and schema ownership remain with the privileged bootstrap role.
--   Tables, sequences, and functions created later by Alembic are owned by the
--   migration user (typically "butlers"), which is required for non-privileged
--   future ALTER TABLE migrations to succeed.

-- Stop the documented psql -f invocation at the first rejected safety check.
\set ON_ERROR_STOP on

-- ── Read-only bootstrap preflight ───────────────────────────────────────────
-- INITIAL_READ_ONLY_BOOTSTRAP_PREFLIGHT: keep before every DDL/DCL mutation.

-- Refuse an unsafe connecting-user override before extension installation or
-- any role, membership, schema, or ACL mutation. The configured migration user
-- is deliberately a normal role and must never bootstrap its own privileges.
DO $$
DECLARE
    _migration_user NAME := COALESCE(
        NULLIF(current_setting('butlers.connecting_user', true), ''),
        'butlers'
    )::name;
    _amendment_target TEXT := COALESCE(
        NULLIF(current_setting('butlers.connecting_user', true), ''), 'butlers'
    );
    _amendment_oid OID;
    _amendment_owner OID;
    _amendment_kind "char";
    _amendment_persistence "char";
    _amendment_target_oid OID;
    _amendment_target_safe BOOLEAN;
    _bootstrap_oid OID;
    _rotate_from TEXT;
    _rotate_oid OID;
    _rotate_owned BIGINT;
    _rotate_default_acls BIGINT;
BEGIN
    -- Clear even a previous failed invocation's session snapshots before checks.
    PERFORM set_config('butlers.bootstrap_amendment_oid', '', false);
    PERFORM set_config('butlers.bootstrap_amendment_owner', '', false);
    PERFORM set_config('butlers.bootstrap_amendment_target', '', false);
    PERFORM set_config('butlers.bootstrap_amendment_target_oid', '', false);
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = _migration_user) THEN
        RAISE EXCEPTION
            'Migration/runtime user "%" does not exist. Create it first or set PGOPTIONS="-c butlers.connecting_user=<existing role>".',
            _migration_user;
    END IF;
    IF current_user::name = _migration_user THEN
        RAISE EXCEPTION 'restore-drill admin bootstrap cannot run as the shared migration role';
    END IF;
    IF NOT COALESCE(
        (SELECT rolsuper FROM pg_roles WHERE rolname = current_user),
        false
    ) THEN
        RAISE EXCEPTION 'restore-drill admin bootstrap requires a cluster superuser';
    END IF;

    -- MIGRATION_ROLE_ROTATION_READ_ONLY_PREFLIGHT (bu-dss7he.6 S5): opt-in through
    -- butlers.rotate_migration_role_from. The old login must own nothing here, which is
    -- the state `butlers db transfer-ownership` leaves. That is the same owned set it
    -- checks: everything except default privileges, which REASSIGN OWNED leaves behind and
    -- this replay re-creates for the connecting user. The pins move further down.
    _rotate_from := NULLIF(current_setting('butlers.rotate_migration_role_from', true), '');
    IF _rotate_from IS NOT NULL THEN
        IF _rotate_from = _migration_user::text THEN
            RAISE EXCEPTION 'migration-role rotation needs a connecting user other than %',
                _rotate_from;
        END IF;
        SELECT oid INTO _rotate_oid FROM pg_roles WHERE rolname::text = _rotate_from;
        IF _rotate_oid IS NULL THEN
            RAISE EXCEPTION 'migration-role rotation: role % does not exist', _rotate_from;
        END IF;
        SELECT count(*) FILTER (WHERE d.classid <> 'pg_catalog.pg_default_acl'::regclass),
               count(*) FILTER (WHERE d.classid = 'pg_catalog.pg_default_acl'::regclass)
          INTO _rotate_owned, _rotate_default_acls
          FROM pg_shdepend AS d
         WHERE d.refclassid = 'pg_catalog.pg_authid'::regclass
           AND d.refobjid = _rotate_oid
           AND d.deptype = 'o'
           AND d.dbid = (SELECT oid FROM pg_database WHERE datname = current_database());
        IF _rotate_owned > 0 OR EXISTS (
            SELECT FROM pg_database
            WHERE datname = current_database() AND datdba = _rotate_oid
        ) THEN
            RAISE EXCEPTION
                'migration-role rotation refused: % still owns % object(s) here; run butlers db transfer-ownership first',
                _rotate_from, _rotate_owned;
        END IF;
        IF _rotate_default_acls > 0 THEN
            RAISE NOTICE
                'migration-role rotation: % keeps % default-privilege entries; they govern only objects it creates',
                _rotate_from, _rotate_default_acls;
        END IF;
    END IF;

    _amendment_oid := to_regclass('public.insight_amendments');
    -- AMENDMENT_OWNER_READ_ONLY_PREFLIGHT: no ownership or ACL side effects.
    -- Keep exact text lookup: casting a configured name first can truncate it.
    IF _amendment_oid IS NOT NULL THEN
        SELECT oid INTO _bootstrap_oid FROM pg_roles WHERE rolname = current_user;
        -- BYPASSRLS is tolerated here only: this script strips it from the ordinary
        -- migration login in the role normalization below, before ownership moves.
        -- The ownership block further down still refuses a bypassing target.
        SELECT oid,
               rolcanlogin AND NOT (rolsuper OR rolcreaterole OR rolcreatedb
                                    OR rolreplication)
          INTO _amendment_target_oid, _amendment_target_safe
          FROM pg_roles WHERE rolname::text = _amendment_target;
        IF NOT COALESCE(_amendment_target_safe, false)
           OR _amendment_target_oid = _bootstrap_oid
           OR _amendment_target ~ '^(butler_|connector_|restore_drill_)'
           OR _amendment_target IN (
               'dnd_generation_owner', 'runtime_attention_outbox_owner', 'dashboard_auth_api',
               'qa_handoff_projector'
           ) THEN
            RAISE EXCEPTION 'amendment ownership requires the configured ordinary migration login';
        END IF;
        SELECT relowner, relkind, relpersistence
          INTO _amendment_owner, _amendment_kind, _amendment_persistence
          FROM pg_class WHERE oid = _amendment_oid;
        IF _amendment_kind IS DISTINCT FROM 'r'::"char"
           OR _amendment_persistence IS DISTINCT FROM 'p'::"char" THEN
            RAISE EXCEPTION 'amendment ownership requires the qualified ordinary persistent table';
        END IF;
        IF _amendment_owner IS NULL
           OR _amendment_owner NOT IN (_bootstrap_oid, _amendment_target_oid) THEN
            RAISE EXCEPTION 'amendment ownership refuses an unexpected existing owner';
        END IF;
        -- The two core_255 definers converge with the table (bu-jjv2du), same owner rule.
        IF EXISTS (
            SELECT 1 FROM pg_proc
            WHERE oid IN (
                to_regprocedure('public.enqueue_premise_amendments(text, text, timestamptz, text)'),
                to_regprocedure('public.resolve_finance_bill_status(uuid)')
            )
              AND proowner NOT IN (_bootstrap_oid, _amendment_target_oid)
        ) THEN
            RAISE EXCEPTION 'definer ownership refuses an unexpected existing owner';
        END IF;
    END IF;
    -- Session-only snapshots bind the later DO to this actual catalog read.
    -- Every full script invocation overwrites them; they grant no authority.
    PERFORM set_config('butlers.bootstrap_amendment_oid',
                       COALESCE(_amendment_oid::text, ''), false);
    PERFORM set_config('butlers.bootstrap_amendment_owner',
                       COALESCE(_amendment_owner::text, ''), false);
    PERFORM set_config('butlers.bootstrap_amendment_target', _amendment_target, false);
    PERFORM set_config('butlers.bootstrap_amendment_target_oid',
                       COALESCE(_amendment_target_oid::text, ''), false);
END;
$$;

-- ── Migration-role rotation (bu-dss7he.6 S5) ────────────────────────────────
-- Opt-in, superuser only: PGOPTIONS="-c butlers.connecting_user=<migrator>
--   -c butlers.rotate_migration_role_from=<old shared login>". Unset, this block does
-- nothing. Set, the preflight above has already refused unless the old login owns
-- nothing here. This block then re-points the six bootstrap_configuration pins from the
-- old login to the connecting user, all six or none (one DO block). See
-- docs/data_and_storage/migrator-login.md. DND fencing objects and purpose owners are
-- not touched.
DO $migration_role_rotation$
DECLARE
    _old NAME := NULLIF(current_setting('butlers.rotate_migration_role_from', true), '')::name;
    _new NAME := COALESCE(
        NULLIF(current_setting('butlers.connecting_user', true), ''), 'butlers'
    )::name;
    _pin REGCLASS;
    _current NAME;
BEGIN
    IF _old IS NULL THEN
        RETURN;
    END IF;
    FOREACH _pin IN ARRAY ARRAY[
        to_regclass('restore_drill_executor_admin.bootstrap_configuration'),
        to_regclass('dnd_generation_admin.bootstrap_configuration'),
        to_regclass('runtime_attention_admin.bootstrap_configuration'),
        to_regclass('dashboard_attention.bootstrap_configuration'),
        to_regclass('dashboard_stepup.bootstrap_configuration'),
        to_regclass('perception_admin.bootstrap_configuration')
    ] LOOP
        CONTINUE WHEN _pin IS NULL;
        EXECUTE format('SELECT migration_role FROM %s WHERE singleton', _pin) INTO _current;
        IF _current IS NULL OR _current = _new THEN
            CONTINUE;
        END IF;
        IF _current <> _old THEN
            RAISE EXCEPTION 'migration-role rotation refused: % pins %, not %',
                _pin, _current, _old;
        END IF;
        EXECUTE format('UPDATE %s SET migration_role = $1 WHERE singleton', _pin) USING _new;
    END LOOP;
END
$migration_role_rotation$;

-- ── Extensions ────────────────────────────────────────────────────────────────

CREATE EXTENSION IF NOT EXISTS "pgcrypto";
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";
CREATE EXTENSION IF NOT EXISTS "vector";
CREATE EXTENSION IF NOT EXISTS "pg_trgm";

-- ── Roles, schemas, grants, and default privileges ───────────────────────────

DO $$
DECLARE
    _butler_schemas TEXT[] := ARRAY[
        'chronicler',
        'concierge',
        'education',
        'finance',
        'general',
        'health',
        'home',
        'lifestyle',
        'messenger',
        'qa',
        'relationship',
        'switchboard',
        'travel'
    ];
    _connector_schema TEXT := 'connectors';
    _switchboard_schema TEXT := 'switchboard';
    _managed_schemas TEXT[] := ARRAY[
        'chronicler',
        'concierge',
        'education',
        'finance',
        'general',
        'health',
        'home',
        'lifestyle',
        'messenger',
        'qa',
        'relationship',
        'switchboard',
        'travel',
        'connectors'
    ];
    _butler_roles TEXT[] := ARRAY[
        'butler_chronicler_rw',
        'butler_concierge_rw',
        'butler_education_rw',
        'butler_finance_rw',
        'butler_general_rw',
        'butler_health_rw',
        'butler_home_rw',
        'butler_lifestyle_rw',
        'butler_messenger_rw',
        'butler_qa_rw',
        'butler_relationship_rw',
        'butler_switchboard_rw',
        'butler_travel_rw'
    ];
    _connector_role TEXT := 'connector_writer';
    _all_runtime_roles TEXT[] := ARRAY[
        'butler_chronicler_rw',
        'butler_concierge_rw',
        'butler_education_rw',
        'butler_finance_rw',
        'butler_general_rw',
        'butler_health_rw',
        'butler_home_rw',
        'butler_lifestyle_rw',
        'butler_messenger_rw',
        'butler_qa_rw',
        'butler_relationship_rw',
        'butler_switchboard_rw',
        'butler_travel_rw',
        'connector_writer'
    ];
    _restore_drill_executor_role TEXT := 'restore_drill_executor';
    _restore_drill_executor_owner_role TEXT := 'restore_drill_executor_owner';
    _restore_drill_audit_writer_role TEXT := 'restore_drill_executor_audit_writer';
    _restore_drill_executor_schema TEXT := 'restore_drill_executor';
    _optional_calendar_role TEXT := 'butler_calendar_rw';
    _cnpg_metrics_exporter_role TEXT := 'cnpg_metrics_exporter';
    _migration_user TEXT := COALESCE(NULLIF(current_setting('butlers.connecting_user', true), ''), 'butlers');
    _db_name TEXT := current_database();
    _schema TEXT;
    _role TEXT;
    _table TEXT;
    _idx INTEGER;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = _migration_user) THEN
        RAISE EXCEPTION
            'Migration/runtime user "%" does not exist. Create it first or set PGOPTIONS="-c butlers.connecting_user=<existing role>".',
            _migration_user;
    END IF;

    -- The migration/connecting user is shared by migrations and normal
    -- dashboard/runtime processes. It must never retain a privileged recovery
    -- capability that could bypass the isolated executor boundary.
    EXECUTE format(
        'ALTER ROLE %I NOSUPERUSER NOCREATEROLE NOREPLICATION NOCREATEDB NOBYPASSRLS',
        _migration_user
    );

    -- Ensure the migration/runtime user can connect and create objects in the
    -- schemas it manages. Tables/functions created later remain owned by that
    -- user, which lets unprivileged Alembic runs alter them in future.
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO %I', _db_name, _migration_user);
    EXECUTE format('GRANT USAGE, CREATE ON SCHEMA public TO %I', _migration_user);

    -- Create managed schemas up front so Alembic can run without privileged
    -- follow-up and so reruns can bootstrap newly-added schemas.
    FOREACH _schema IN ARRAY _managed_schemas LOOP
        EXECUTE format('CREATE SCHEMA IF NOT EXISTS %I', _schema);
        EXECUTE format('GRANT USAGE, CREATE ON SCHEMA %I TO %I', _schema, _migration_user);
    END LOOP;

    -- Create runtime roles if missing. LOGIN matches the current migration
    -- baseline; these roles are normally used through SET ROLE rather than
    -- direct logins.
    FOREACH _role IN ARRAY _all_runtime_roles LOOP
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = _role) THEN
            EXECUTE format('CREATE ROLE %I LOGIN NOCREATEDB', _role);
            RAISE NOTICE 'Created role "%"', _role;
        END IF;
        -- Existing normal runtime roles may predate this bootstrap. Normalize
        -- every cluster-level privilege while preserving their LOGIN and
        -- INHERIT semantics and the migration user's explicit memberships.
        EXECUTE format(
            'ALTER ROLE %I NOSUPERUSER NOCREATEROLE NOREPLICATION NOCREATEDB NOBYPASSRLS',
            _role
        );
    END LOOP;

    -- Calendar is an optional module role created best-effort by core_140/142.
    -- Do not create it or grant it to the migration user here; when it exists,
    -- it remains a normal login with no cluster-level recovery capability.
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = _optional_calendar_role) THEN
        EXECUTE format(
            'ALTER ROLE %I NOSUPERUSER NOCREATEROLE NOREPLICATION NOCREATEDB NOBYPASSRLS',
            _optional_calendar_role
        );
    END IF;

    -- Reserve a distinct executor role without making it a normal runtime
    -- login. The one-shot managed provisioner is the only path that enables
    -- LOGIN + CREATEDB and supplies its file-backed password.
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = _restore_drill_executor_role) THEN
        EXECUTE format(
            'CREATE ROLE %I NOLOGIN NOINHERIT NOSUPERUSER NOCREATEROLE NOREPLICATION NOCREATEDB',
            _restore_drill_executor_role
        );
        RAISE NOTICE 'Reserved isolated restore-drill executor role "%"', _restore_drill_executor_role;
    END IF;
    -- Preserve the provisioner's LOGIN/CREATEDB attributes on re-runs while
    -- continuously repairing the remaining least-privilege attributes.
    EXECUTE format(
        'ALTER ROLE %I NOINHERIT NOSUPERUSER NOCREATEROLE NOREPLICATION NOBYPASSRLS',
        _restore_drill_executor_role
    );

    -- A distinct NOLOGIN owner holds the SECURITY DEFINER functions. The
    -- executor can call the narrow interface but cannot alter it, while the
    -- shared migration/dashboard login does not retain owner bypasses.
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = _restore_drill_executor_owner_role) THEN
        EXECUTE format(
            'CREATE ROLE %I NOLOGIN NOINHERIT NOSUPERUSER NOCREATEROLE NOREPLICATION NOCREATEDB',
            _restore_drill_executor_owner_role
        );
        RAISE NOTICE 'Created restore-drill interface owner "%"', _restore_drill_executor_owner_role;
    END IF;
    EXECUTE format(
        'ALTER ROLE %I NOLOGIN NOINHERIT NOSUPERUSER NOCREATEROLE NOREPLICATION NOCREATEDB NOBYPASSRLS',
        _restore_drill_executor_owner_role
    );
    -- The public-audit projection uses a second, purpose-bound NOLOGIN owner.
    -- It has no private-ledger authority, so a mutable public.audit_log trigger
    -- cannot run with the result-owner's effective privileges.
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = _restore_drill_audit_writer_role) THEN
        EXECUTE format(
            'CREATE ROLE %I NOLOGIN NOINHERIT NOSUPERUSER NOCREATEROLE NOREPLICATION NOCREATEDB',
            _restore_drill_audit_writer_role
        );
        RAISE NOTICE 'Created restore-drill audit projection writer "%"', _restore_drill_audit_writer_role;
    END IF;
    EXECUTE format(
        'ALTER ROLE %I NOLOGIN NOINHERIT NOSUPERUSER NOCREATEROLE NOREPLICATION NOCREATEDB NOBYPASSRLS',
        _restore_drill_audit_writer_role
    );
    EXECUTE format(
        'CREATE SCHEMA IF NOT EXISTS %I AUTHORIZATION %I',
        _restore_drill_executor_schema,
        _restore_drill_executor_owner_role
    );
    EXECUTE format(
        'ALTER SCHEMA %I OWNER TO %I',
        _restore_drill_executor_schema,
        _restore_drill_executor_owner_role
    );
    EXECUTE format('REVOKE ALL PRIVILEGES ON SCHEMA %I FROM PUBLIC', _restore_drill_executor_schema);

    -- No normal role may assume the executor or vice versa. The second revoke
    -- direction prevents a compromised executor from inheriting ordinary
    -- application privileges through a role membership.
    EXECUTE format('REVOKE %I FROM %I', _restore_drill_executor_role, _migration_user);
    EXECUTE format('REVOKE %I FROM %I', _migration_user, _restore_drill_executor_role);
    EXECUTE format('REVOKE %I FROM %I', _restore_drill_executor_owner_role, _migration_user);
    EXECUTE format('REVOKE %I FROM %I', _migration_user, _restore_drill_executor_owner_role);
    EXECUTE format('REVOKE %I FROM %I', _restore_drill_audit_writer_role, _migration_user);
    EXECUTE format('REVOKE %I FROM %I', _migration_user, _restore_drill_audit_writer_role);
    EXECUTE format('REVOKE %I FROM %I', _restore_drill_audit_writer_role, _restore_drill_executor_role);
    EXECUTE format('REVOKE %I FROM %I', _restore_drill_executor_role, _restore_drill_audit_writer_role);
    EXECUTE format('REVOKE %I FROM %I', _restore_drill_audit_writer_role, _restore_drill_executor_owner_role);
    EXECUTE format('REVOKE %I FROM %I', _restore_drill_executor_owner_role, _restore_drill_audit_writer_role);
    FOREACH _role IN ARRAY _all_runtime_roles LOOP
        EXECUTE format('REVOKE %I FROM %I', _restore_drill_executor_role, _role);
        EXECUTE format('REVOKE %I FROM %I', _role, _restore_drill_executor_role);
        EXECUTE format('REVOKE %I FROM %I', _restore_drill_executor_owner_role, _role);
        EXECUTE format('REVOKE %I FROM %I', _role, _restore_drill_executor_owner_role);
        EXECUTE format('REVOKE %I FROM %I', _restore_drill_audit_writer_role, _role);
        EXECUTE format('REVOKE %I FROM %I', _role, _restore_drill_audit_writer_role);
    END LOOP;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = _optional_calendar_role) THEN
        EXECUTE format(
            'REVOKE %I FROM %I',
            _restore_drill_executor_role,
            _optional_calendar_role
        );
        EXECUTE format(
            'REVOKE %I FROM %I',
            _optional_calendar_role,
            _restore_drill_executor_role
        );
        EXECUTE format(
            'REVOKE %I FROM %I',
            _restore_drill_executor_owner_role,
            _optional_calendar_role
        );
        EXECUTE format(
            'REVOKE %I FROM %I',
            _optional_calendar_role,
            _restore_drill_executor_owner_role
        );
        EXECUTE format(
            'REVOKE %I FROM %I',
            _restore_drill_audit_writer_role,
            _optional_calendar_role
        );
        EXECUTE format(
            'REVOKE %I FROM %I',
            _optional_calendar_role,
            _restore_drill_audit_writer_role
        );
    END IF;

    -- The executor may connect but receives no general public-schema access.
    -- The post-migration fixed ownership finalizer grants only its dedicated
    -- schema USAGE and the two exact functions.
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO %I', _db_name, _restore_drill_executor_role);
    EXECUTE format('REVOKE TEMPORARY ON DATABASE %I FROM %I', _db_name, _restore_drill_executor_role);
    EXECUTE format('REVOKE ALL PRIVILEGES ON SCHEMA public FROM %I', _restore_drill_executor_role);
    EXECUTE format('REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM %I', _restore_drill_executor_role);
    EXECUTE format('REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public FROM %I', _restore_drill_executor_role);
    EXECUTE format('REVOKE ALL PRIVILEGES ON ALL FUNCTIONS IN SCHEMA public FROM %I', _restore_drill_executor_role);
    EXECUTE format('REVOKE ALL PRIVILEGES ON SCHEMA %I FROM %I', _restore_drill_executor_schema, _restore_drill_executor_role);
    EXECUTE format('REVOKE ALL PRIVILEGES ON SCHEMA %I FROM %I', _restore_drill_executor_schema, _migration_user);
    EXECUTE format('REVOKE ALL PRIVILEGES ON SCHEMA %I FROM %I', _restore_drill_executor_schema, _restore_drill_audit_writer_role);
    EXECUTE format('REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA %I FROM %I', _restore_drill_executor_schema, _restore_drill_audit_writer_role);
    EXECUTE format('REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA %I FROM %I', _restore_drill_executor_schema, _restore_drill_audit_writer_role);
    EXECUTE format('REVOKE ALL PRIVILEGES ON ALL FUNCTIONS IN SCHEMA %I FROM %I', _restore_drill_executor_schema, _restore_drill_audit_writer_role);
    FOREACH _role IN ARRAY _all_runtime_roles LOOP
        EXECUTE format('REVOKE ALL PRIVILEGES ON SCHEMA %I FROM %I', _restore_drill_executor_schema, _role);
    END LOOP;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = _optional_calendar_role) THEN
        EXECUTE format(
            'REVOKE ALL PRIVILEGES ON SCHEMA %I FROM %I',
            _restore_drill_executor_schema,
            _optional_calendar_role
        );
    END IF;

    -- Allow the migration/runtime user to SET ROLE into each runtime role.
    -- On PostgreSQL 16+, bare membership is not sufficient if the membership
    -- row lacks SET TRUE. Re-issuing the grants with explicit option flags is
    -- idempotent and repairs older memberships that only had ADMIN OPTION.
    FOREACH _role IN ARRAY _all_runtime_roles LOOP
        EXECUTE format('GRANT %I TO %I WITH INHERIT TRUE', _role, _migration_user);
        EXECUTE format('GRANT %I TO %I WITH SET TRUE', _role, _migration_user);
    END LOOP;

    -- Butler runtime roles: own-schema DML + broad public DML for shared data.
    FOR _idx IN 1 .. array_length(_butler_schemas, 1) LOOP
        _schema := _butler_schemas[_idx];
        _role := _butler_roles[_idx];

        EXECUTE format('GRANT CONNECT ON DATABASE %I TO %I', _db_name, _role);
        EXECUTE format('GRANT USAGE, CREATE ON SCHEMA %I TO %I', _schema, _role);
        EXECUTE format(
            'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA %I TO %I',
            _schema,
            _role
        );
        -- A runtime role never holds TRIGGER or REFERENCES on its own-schema tables
        -- (core_400); a replay over an older database takes them back.
        EXECUTE format(
            'REVOKE TRIGGER, REFERENCES ON ALL TABLES IN SCHEMA %I FROM %I',
            _schema,
            _role
        );
        EXECUTE format(
            'GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA %I TO %I',
            _schema,
            _role
        );
        EXECUTE format(
            'GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA %I TO %I',
            _schema,
            _role
        );

        EXECUTE format('GRANT USAGE ON SCHEMA public TO %I', _role);
        EXECUTE format(
            'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO %I',
            _role
        );
        EXECUTE format(
            'GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA public TO %I',
            _role
        );

        EXECUTE format(
            'ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA %I GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO %I',
            _migration_user,
            _schema,
            _role
        );
        EXECUTE format(
            'ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA %I REVOKE TRIGGER, REFERENCES ON TABLES FROM %I',
            _migration_user,
            _schema,
            _role
        );
        EXECUTE format(
            'ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA %I GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO %I',
            _migration_user,
            _schema,
            _role
        );
        EXECUTE format(
            'ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA %I GRANT EXECUTE ON FUNCTIONS TO %I',
            _migration_user,
            _schema,
            _role
        );

        EXECUTE format(
            'ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO %I',
            _migration_user,
            _role
        );
        EXECUTE format(
            'ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA public GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO %I',
            _migration_user,
            _role
        );
        EXECUTE format(
            'ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA public REVOKE EXECUTE ON FUNCTIONS FROM %I',
            _migration_user,
            _role
        );

        -- Exact invoker boundary installed by core_315. Replay also repairs
        -- late-created canonical roles without depending on creator defaults.
        IF to_regprocedure('public.invalidate_memory_projection(text,text,uuid[],timestamptz,boolean,boolean)') IS NOT NULL THEN
            REVOKE EXECUTE ON FUNCTION public.invalidate_memory_projection(text,text,uuid[],timestamptz,boolean,boolean) FROM PUBLIC;
            EXECUTE format('GRANT SELECT, UPDATE ON public.memory_catalog TO %I', _role);
            EXECUTE format('GRANT SELECT, DELETE ON public.entity_graph_edges TO %I', _role);
            EXECUTE format('GRANT EXECUTE ON FUNCTION public.invalidate_memory_projection(text,text,uuid[],timestamptz,boolean,boolean) TO %I', _role);
        END IF;

        -- Butler roles may read connector-owned tables (for dashboards/routes).
        EXECUTE format('GRANT USAGE ON SCHEMA %I TO %I', _connector_schema, _role);
        EXECUTE format(
            'GRANT SELECT ON ALL TABLES IN SCHEMA %I TO %I',
            _connector_schema,
            _role
        );
        EXECUTE format(
            'ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA %I GRANT SELECT ON TABLES TO %I',
            _migration_user,
            _connector_schema,
            _role
        );
    END LOOP;

    -- Relationship, Messenger and Travel jobs read switchboard.message_inbox, so their runtime
    -- roles need USAGE on the switchboard schema. The table-level SELECT is not granted here:
    -- core_339 and sw_079 grant it on message_inbox alone.  A schema-wide SELECT or default
    -- privilege here would re-widen reads (butler_secrets, future tables) on every bootstrap
    -- rerun, so the bootstrap never grants either (bu-svqpzo.13).
    FOREACH _role IN ARRAY ARRAY[
        'butler_relationship_rw', 'butler_messenger_rw', 'butler_travel_rw'
    ] LOOP
        EXECUTE format('GRANT USAGE ON SCHEMA %I TO %I', _switchboard_schema, _role);
    END LOOP;

    -- Chronicler reads only the specific evidence surfaces declared in RFC 0014
    -- source compatibility contracts (butler_chronicler_rw = read-only role).
    --
    -- Approved evidence surfaces (v1):
    --   {schema}.sessions               — CoreSessionsAdapter (all butler schemas)
    --   {schema}.calendar_event_instances — CalendarCompletedAdapter (optional)
    --   {schema}.calendar_events + {schema}.calendar_sources — required
    --                                      companions for the calendar join
    --   {schema}.calendar_event_entities — optional participant resolution
    --   public.google_accounts          — optional calendar-owner resolution
    --   relationship.entity_facts       — CoreSessionsAdapter contact resolution
    --                                      (bu-hjo3i) + comms.message_bursts
    --                                      participant resolution (bu-jc6htw.1)
    --   relationship.address_geocodes   — owner anchor-address coordinates
    --                                      (bu-r3fmja.3)
    --
    -- Planned (PLANNED compatibility; tables may not yet exist):
    --   connectors.steam_play_history
    --   connectors.owntracks_points
    --   connectors.home_assistant_history
    --
    -- Adding a new evidence surface requires an explicit grant here plus a
    -- compatibility declaration in src/butlers/chronicler/contracts.py.
    -- Do NOT restore GRANT SELECT ON ALL TABLES — that violates RFC 0014 §D1.
    -- init-db runs before Alembic's specialist core migrations on a fresh
    -- install. Its guarded calendar grants therefore cover existing/legacy
    -- tables and reruns; core_207 is the post-calendar convergence point for
    -- fresh installs and must retain the same explicit allowlist.
    FOR _idx IN 1 .. array_length(_butler_schemas, 1) LOOP
        _schema := _butler_schemas[_idx];
        IF _schema = 'chronicler' THEN
            CONTINUE;
        END IF;
        EXECUTE format('GRANT USAGE ON SCHEMA %I TO %I', _schema, 'butler_chronicler_rw');
        -- sessions (CoreSessionsAdapter — present in every butler schema)
        IF EXISTS (
            SELECT 1 FROM information_schema.tables
            WHERE table_schema = _schema AND table_name = 'sessions'
        ) THEN
            EXECUTE format(
                'GRANT SELECT ON TABLE %I.sessions TO butler_chronicler_rw',
                _schema
            );
        END IF;
        -- calendar_event_instances (CalendarCompletedAdapter — optional module)
        IF EXISTS (
            SELECT 1 FROM information_schema.tables
            WHERE table_schema = _schema AND table_name = 'calendar_event_instances'
        ) THEN
            EXECUTE format(
                'GRANT SELECT ON TABLE %I.calendar_event_instances TO butler_chronicler_rw',
                _schema
            );
        END IF;
        -- calendar_events + calendar_sources (required join companions for
        -- CalendarCompletedAdapter's completed-instance projection).
        FOREACH _table IN ARRAY ARRAY[
            'calendar_events',
            'calendar_sources',
            'calendar_event_entities'
        ] LOOP
            IF EXISTS (
                SELECT 1 FROM information_schema.tables
                WHERE table_schema = _schema AND table_name = _table
            ) THEN
                EXECUTE format(
                    'GRANT SELECT ON TABLE %I.%I TO butler_chronicler_rw',
                    _schema,
                    _table
                );
            END IF;
        END LOOP;
        -- public.google_accounts (optional calendar-owner resolution).  Keep
        -- this explicit alongside the calendar surface grants so a bootstrap
        -- does not depend on the broad shared-public role block above.
        IF EXISTS (
            SELECT 1 FROM information_schema.tables
            WHERE table_schema = 'public' AND table_name = 'google_accounts'
        ) THEN
            EXECUTE 'GRANT SELECT ON TABLE public.google_accounts TO butler_chronicler_rw';
        END IF;
        -- entity_facts (CoreSessionsAdapter contact resolution + the
        -- comms.message_bursts participant resolution — relationship schema only)
        IF _schema = 'relationship' AND EXISTS (
            SELECT 1 FROM information_schema.tables
            WHERE table_schema = _schema AND table_name = 'entity_facts'
        ) THEN
            EXECUTE format(
                'GRANT SELECT ON TABLE %I.entity_facts TO butler_chronicler_rw',
                _schema
            );
        END IF;
        -- address_geocodes (owner anchor-address coordinates, bu-r3fmja.3 /
        -- chronicler-situational-inference; relationship schema only). rel_038 grants
        -- it on creation; this keeps reruns convergent.
        IF _schema = 'relationship' AND EXISTS (
            SELECT 1 FROM information_schema.tables
            WHERE table_schema = _schema AND table_name = 'address_geocodes'
        ) THEN
            EXECUTE format(
                'GRANT SELECT ON TABLE %I.address_geocodes TO butler_chronicler_rw',
                _schema
            );
        END IF;
    END LOOP;

    -- Connectors evidence surfaces for PLANNED adapters (grant when tables exist).
    EXECUTE format('GRANT USAGE ON SCHEMA %I TO %I', _connector_schema, 'butler_chronicler_rw');
    FOREACH _table IN ARRAY ARRAY[
        'steam_play_history',
        'steam_status_history',
        'owntracks_points',
        'home_assistant_history'
    ] LOOP
        IF EXISTS (
            SELECT 1 FROM information_schema.tables
            WHERE table_schema = _connector_schema AND table_name = _table
        ) THEN
            EXECUTE format(
                'GRANT SELECT ON TABLE %I.%I TO butler_chronicler_rw',
                _connector_schema,
                _table
            );
        END IF;
    END LOOP;

    -- Connector role: write access to connector schema, switchboard operational
    -- tables, and shared public tables.
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO %I', _db_name, _connector_role);
    EXECUTE format('GRANT USAGE, CREATE ON SCHEMA %I TO %I', _connector_schema, _connector_role);
    EXECUTE format(
        'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA %I TO %I',
        _connector_schema,
        _connector_role
    );
    EXECUTE format(
        'GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA %I TO %I',
        _connector_schema,
        _connector_role
    );
    EXECUTE format(
        'GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA %I TO %I',
        _connector_schema,
        _connector_role
    );
    EXECUTE format('GRANT USAGE ON SCHEMA %I TO %I', _switchboard_schema, _connector_role);
    EXECUTE format(
        'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA %I TO %I',
        _switchboard_schema,
        _connector_role
    );
    EXECUTE format(
        'GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA %I TO %I',
        _switchboard_schema,
        _connector_role
    );
    EXECUTE format('GRANT USAGE ON SCHEMA public TO %I', _connector_role);
    EXECUTE format(
        'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO %I',
        _connector_role
    );
    EXECUTE format(
        'GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA public TO %I',
        _connector_role
    );

    EXECUTE format(
        'ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA %I GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO %I',
        _migration_user,
        _connector_schema,
        _connector_role
    );
    EXECUTE format(
        'ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA %I GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO %I',
        _migration_user,
        _connector_schema,
        _connector_role
    );
    EXECUTE format(
        'ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA %I GRANT EXECUTE ON FUNCTIONS TO %I',
        _migration_user,
        _connector_schema,
        _connector_role
    );
    EXECUTE format(
        'ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA %I GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO %I',
        _migration_user,
        _switchboard_schema,
        _connector_role
    );
    EXECUTE format(
        'ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA %I GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO %I',
        _migration_user,
        _switchboard_schema,
        _connector_role
    );
    EXECUTE format(
        'ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO %I',
        _migration_user,
        _connector_role
    );
    EXECUTE format(
        'ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA public GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO %I',
        _migration_user,
        _connector_role
    );

    -- connectors.evidence_journal holds full message content and is append-only evidence
    -- (core_361): connector_writer inserts and reads it, and no other role holds any privilege.
    -- The blanket fleet and connector grants above (and the connectors-schema default
    -- privileges) must not leave a butler role able to read it, or the writer able to rewrite it.
    IF to_regclass('connectors.evidence_journal') IS NOT NULL THEN
        EXECUTE 'REVOKE ALL ON TABLE connectors.evidence_journal FROM PUBLIC';
        FOR _role IN
            SELECT r.rolname
            FROM pg_class c
            CROSS JOIN LATERAL aclexplode(c.relacl) AS a
            JOIN pg_roles r ON r.oid = a.grantee
            WHERE c.oid = 'connectors.evidence_journal'::regclass
              AND a.grantee <> c.relowner
              AND r.rolname <> _connector_role
        LOOP
            EXECUTE format('REVOKE ALL ON TABLE connectors.evidence_journal FROM %I', _role);
        END LOOP;
        EXECUTE format(
            'REVOKE UPDATE, DELETE, TRUNCATE ON TABLE connectors.evidence_journal FROM %I',
            _connector_role
        );
    END IF;

    -- connectors.calendar_event_revisions keeps verbatim titles, locations and attendees and is
    -- append-only history (core_369): connector_writer inserts and reads it, butler_chronicler_rw
    -- reads it, and no other role holds any privilege.
    IF to_regclass('connectors.calendar_event_revisions') IS NOT NULL THEN
        EXECUTE 'REVOKE ALL ON TABLE connectors.calendar_event_revisions FROM PUBLIC';
        FOR _role IN
            SELECT r.rolname
            FROM pg_class c
            CROSS JOIN LATERAL aclexplode(c.relacl) AS a
            JOIN pg_roles r ON r.oid = a.grantee
            WHERE c.oid = 'connectors.calendar_event_revisions'::regclass
              AND a.grantee <> c.relowner
              AND r.rolname NOT IN (_connector_role, 'butler_chronicler_rw')
        LOOP
            EXECUTE format(
                'REVOKE ALL ON TABLE connectors.calendar_event_revisions FROM %I', _role
            );
        END LOOP;
        EXECUTE format(
            'REVOKE UPDATE, DELETE, TRUNCATE ON TABLE connectors.calendar_event_revisions '
            'FROM %I',
            _connector_role
        );
        EXECUTE
            'REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON TABLE '
            'connectors.calendar_event_revisions FROM butler_chronicler_rw';
        EXECUTE
            'GRANT SELECT ON TABLE connectors.calendar_event_revisions TO butler_chronicler_rw';
    END IF;

    -- Cost claims are append/lifecycle evidence. Generic public-table bootstrap
    -- grants must not make their current assertion, resolution, or audit rows
    -- deletable. Forced RLS remains the authority fence; these revokes keep the
    -- catalog privileges equally narrow after every bootstrap replay.
    IF to_regclass('public.cost_claims') IS NOT NULL THEN
        FOREACH _role IN ARRAY _all_runtime_roles || ARRAY[_connector_role] LOOP
            EXECUTE format(
                'REVOKE DELETE ON TABLE public.cost_claims, '
                'public.cost_claim_resolutions, public.cost_claim_events FROM %I',
                _role
            );
        END LOOP;
    END IF;

    -- public.state holds dashboard-owned control facts (settings.general,
    -- Telegram consent, infra.backup_facts). Only the owner login writes it;
    -- runtime roles read it. Keep core_306's revoke after the broad public
    -- grant above so a bootstrap replay cannot restore runtime DML.
    IF to_regclass('public.state') IS NOT NULL THEN
        FOREACH _role IN ARRAY _all_runtime_roles || ARRAY[_connector_role, _optional_calendar_role] LOOP
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = _role) THEN
                EXECUTE format(
                    'REVOKE INSERT, UPDATE, DELETE ON TABLE public.state FROM %I', _role
                );
                EXECUTE format('GRANT SELECT ON TABLE public.state TO %I', _role);
            END IF;
        END LOOP;
    END IF;

    -- public.consolidation_runs is an append-only audit: each memory-enabled
    -- butler daemon inserts its own rows as butler_<name>_rw, and nothing may
    -- rewrite or erase them. Keep core_308's fence after the broad public grant
    -- so a bootstrap replay cannot restore UPDATE/DELETE (or connector INSERT).
    IF to_regclass('public.consolidation_runs') IS NOT NULL THEN
        FOREACH _role IN ARRAY _all_runtime_roles || ARRAY[_optional_calendar_role] LOOP
            IF _role = _connector_role THEN
                EXECUTE format(
                    'REVOKE INSERT, UPDATE, DELETE ON TABLE public.consolidation_runs FROM %I',
                    _role
                );
                EXECUTE format('GRANT SELECT ON TABLE public.consolidation_runs TO %I', _role);
            ELSIF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = _role) THEN
                EXECUTE format(
                    'REVOKE UPDATE, DELETE ON TABLE public.consolidation_runs FROM %I', _role
                );
                EXECUTE format(
                    'GRANT SELECT, INSERT ON TABLE public.consolidation_runs TO %I', _role
                );
            END IF;
        END LOOP;
    END IF;

    -- public.v_qa_handoff_packets projects structure-only QA handoff packets
    -- for qa_handoff_projector and the table owner only (core_397, bu-ejow5p.10).
    -- Keep the view fenced after the broad public grant above so a bootstrap
    -- replay never opens it to runtime roles.
    IF to_regclass('public.v_qa_handoff_packets') IS NOT NULL THEN
        REVOKE ALL PRIVILEGES ON TABLE public.v_qa_handoff_packets FROM PUBLIC;
        FOREACH _role IN ARRAY _all_runtime_roles || ARRAY[_connector_role, _optional_calendar_role] LOOP
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = _role) THEN
                EXECUTE format(
                    'REVOKE ALL PRIVILEGES ON TABLE public.v_qa_handoff_packets FROM %I',
                    _role
                );
            END IF;
        END LOOP;
    END IF;

    -- public.qa_autonomy_* tables hold the QA per-failure-class trust ladder
    -- (core_399, bu-ejow5p.15). Keep them fenced to butler_qa_rw and table owner
    -- after the broad public grant above so a bootstrap replay never widens them
    -- to non-QA runtime roles.
    IF to_regclass('public.qa_autonomy_classes') IS NOT NULL THEN
        REVOKE ALL PRIVILEGES ON TABLE public.qa_autonomy_classes FROM PUBLIC;
        FOREACH _role IN ARRAY _all_runtime_roles || ARRAY[_connector_role, _optional_calendar_role] LOOP
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = _role) THEN
                EXECUTE format(
                    'REVOKE ALL PRIVILEGES ON TABLE public.qa_autonomy_classes FROM %I',
                    _role
                );
            END IF;
        END LOOP;
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'butler_qa_rw') THEN
            GRANT SELECT, INSERT, UPDATE ON TABLE public.qa_autonomy_classes TO butler_qa_rw;
        END IF;
    END IF;
    IF to_regclass('public.qa_autonomy_suggestions') IS NOT NULL THEN
        REVOKE ALL PRIVILEGES ON TABLE public.qa_autonomy_suggestions FROM PUBLIC;
        FOREACH _role IN ARRAY _all_runtime_roles || ARRAY[_connector_role, _optional_calendar_role] LOOP
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = _role) THEN
                EXECUTE format(
                    'REVOKE ALL PRIVILEGES ON TABLE public.qa_autonomy_suggestions FROM %I',
                    _role
                );
            END IF;
        END LOOP;
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'butler_qa_rw') THEN
            GRANT SELECT, INSERT, UPDATE ON TABLE public.qa_autonomy_suggestions TO butler_qa_rw;
        END IF;
    END IF;
    IF to_regclass('public.qa_autonomy_events') IS NOT NULL THEN
        REVOKE ALL PRIVILEGES ON TABLE public.qa_autonomy_events FROM PUBLIC;
        FOREACH _role IN ARRAY _all_runtime_roles || ARRAY[_connector_role, _optional_calendar_role] LOOP
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = _role) THEN
                EXECUTE format(
                    'REVOKE ALL PRIVILEGES ON TABLE public.qa_autonomy_events FROM %I',
                    _role
                );
            END IF;
        END LOOP;
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'butler_qa_rw') THEN
            GRANT SELECT, INSERT ON TABLE public.qa_autonomy_events TO butler_qa_rw;
        END IF;
    END IF;

    -- CNPG's metrics exporter (a pg_monitor member CNPG creates; declared as
    -- CNPG_METRICS_EXPORTER in butlers.db_authority.grants) lost CONNECT when
    -- core_001 revoked it from PUBLIC, so every exporter query here was denied,
    -- including the replication-slot query behind the RFC 0039 D16 slot alerts.
    -- CONNECT only; local and Docker Postgres have no such role.
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = _cnpg_metrics_exporter_role) THEN
        EXECUTE format('GRANT CONNECT ON DATABASE %I TO %I', _db_name, _cnpg_metrics_exporter_role);
    END IF;

    RAISE NOTICE 'Bootstrap complete for database "%" (migration/runtime user "%")', _db_name, _migration_user;
END
$$;

-- AMENDMENT_OWNER_CONVERGENCE_BEGIN: one atomic, purpose-specific transition.
DO $$
DECLARE
    _target TEXT := COALESCE(
        NULLIF(current_setting('butlers.connecting_user', true), ''), 'butlers'
    );
    _oid OID;
    _owner OID;
    _kind "char";
    _persistence "char";
    _bootstrap OID;
    _target_oid OID;
    _target_safe BOOLEAN;
    _locked_target OID;
    _locked_target_safe BOOLEAN;
    _expected_oid OID := NULLIF(current_setting('butlers.bootstrap_amendment_oid', true), '')::oid;
    _expected_owner OID := NULLIF(current_setting('butlers.bootstrap_amendment_owner', true), '')::oid;
    _expected_target OID := NULLIF(current_setting('butlers.bootstrap_amendment_target_oid', true), '')::oid;
    _definer TEXT;
    _definer_oid OID;
    _definer_owner OID;
BEGIN
    IF NOT COALESCE((SELECT rolsuper FROM pg_roles WHERE rolname = current_user), false) THEN
        RAISE EXCEPTION 'amendment ownership requires the original privileged bootstrap identity';
    END IF;
    _oid := to_regclass('public.insight_amendments');
    IF current_setting('butlers.bootstrap_amendment_oid', true) IS NULL
       OR _oid IS DISTINCT FROM _expected_oid
       OR _target IS DISTINCT FROM current_setting('butlers.bootstrap_amendment_target', true) THEN
        RAISE EXCEPTION 'amendment ownership identity changed after initial preflight';
    END IF;
    IF _oid IS NULL THEN
        RETURN;
    END IF;
    SELECT oid INTO _bootstrap FROM pg_roles WHERE rolname = current_user;
    SELECT oid,
           rolcanlogin AND NOT (rolsuper OR rolcreaterole OR rolcreatedb
                                OR rolreplication OR rolbypassrls)
      INTO _target_oid, _target_safe FROM pg_roles WHERE rolname::text = _target;
    IF NOT COALESCE(_target_safe, false) OR _target_oid = _bootstrap
       OR _target ~ '^(butler_|connector_|restore_drill_)'
       OR _target IN (
           'dnd_generation_owner', 'runtime_attention_outbox_owner', 'dashboard_auth_api',
           'qa_handoff_projector'
       ) THEN
        RAISE EXCEPTION 'amendment ownership requires the configured ordinary migration login';
    END IF;
    IF _target_oid IS DISTINCT FROM _expected_target THEN
        RAISE EXCEPTION 'amendment ownership target changed after initial preflight';
    END IF;
    SELECT relowner, relkind, relpersistence INTO _owner, _kind, _persistence
      FROM pg_class WHERE oid = _oid;
    IF _kind IS DISTINCT FROM 'r'::"char" OR _persistence IS DISTINCT FROM 'p'::"char" THEN
        RAISE EXCEPTION 'amendment ownership requires the qualified ordinary persistent table';
    END IF;
    IF _owner IS DISTINCT FROM _expected_owner THEN
        RAISE EXCEPTION 'amendment ownership owner changed after initial preflight';
    END IF;
    -- The table transition; EXIT leaves it as a no-op so the definers still converge.
    <<amendment_table>>
    BEGIN
        IF _owner = _target_oid THEN
            EXIT amendment_table;
        END IF;
        IF _owner IS DISTINCT FROM _bootstrap THEN
            RAISE EXCEPTION 'amendment ownership refuses an unexpected existing owner';
        END IF;

        LOCK TABLE ONLY public.insight_amendments IN ACCESS EXCLUSIVE MODE NOWAIT;
        SELECT oid,
               rolcanlogin AND NOT (rolsuper OR rolcreaterole OR rolcreatedb
                                    OR rolreplication OR rolbypassrls)
          INTO _locked_target, _locked_target_safe FROM pg_roles WHERE rolname::text = _target;
        SELECT relowner, relkind, relpersistence INTO _owner, _kind, _persistence
          FROM pg_class WHERE oid = _oid;
        IF to_regclass('public.insight_amendments') IS DISTINCT FROM _oid
           OR _kind IS DISTINCT FROM 'r'::"char" OR _persistence IS DISTINCT FROM 'p'::"char"
           OR _owner IS DISTINCT FROM _bootstrap
           OR _locked_target IS DISTINCT FROM _target_oid
           OR NOT COALESCE(_locked_target_safe, false) THEN
            RAISE EXCEPTION 'amendment ownership identity changed before transition';
        END IF;
        EXECUTE format('ALTER TABLE public.insight_amendments OWNER TO %I', _target);
    END;

    -- bu-jjv2du: the table's two core_255 SECURITY DEFINER functions follow it. A
    -- bootstrap-owned definer runs as the superuser and blocks every ordinary CREATE OR
    -- REPLACE (core_312 then fails loud). ALTER FUNCTION OWNER keeps the body, proconfig
    -- and EXECUTE grants (owner references in the ACL follow the new owner). Same rule
    -- as the table: already-target is a no-op, only the bootstrap owner is transferred,
    -- a third owner refuses, and this DO stays atomic with the table transition.
    FOREACH _definer IN ARRAY ARRAY[
        'public.enqueue_premise_amendments(text, text, timestamptz, text)',
        'public.resolve_finance_bill_status(uuid)'
    ] LOOP
        _definer_oid := to_regprocedure(_definer);
        CONTINUE WHEN _definer_oid IS NULL;
        SELECT proowner INTO _definer_owner FROM pg_proc WHERE oid = _definer_oid;
        CONTINUE WHEN _definer_owner = _target_oid;
        IF _definer_owner IS DISTINCT FROM _bootstrap THEN
            RAISE EXCEPTION 'definer ownership refuses an unexpected existing owner';
        END IF;
        EXECUTE format('ALTER FUNCTION %s OWNER TO %I', _definer, _target);
    END LOOP;
END;
$$;
-- AMENDMENT_OWNER_CONVERGENCE_END

-- ── Restore-drill interface bootstrap boundary ──────────────────────────────
--
-- Alembic normally runs as the same NOCREATEDB login used by dashboard-api.
-- That shared login must never stage arbitrary objects in the protected schema:
-- ownership bypasses EXECUTE ACLs, and an ownership finalizer cannot safely
-- infer whether a compatible-looking relation was created by an attacker.  The
-- bootstrap owner instead exposes one fixed no-argument SECURITY DEFINER
-- installer. core_196 invokes it inside its migration transaction, so it
-- creates the exact ledger and functions under the bootstrap owner before the
-- finalizer moves them to the isolated NOLOGIN owner. The schema and both
-- canonical signatures are validated before CREATE OR REPLACE can preserve an
-- attacker-controlled owner. A safe retry can arrive through a different
-- superuser after the trusted schema already exists; its admin objects must be
-- created as that established schema owner rather than the retry runner.

DO $$
DECLARE
    v_migration_role NAME := COALESCE(
        NULLIF(current_setting('butlers.connecting_user', true), ''),
        'butlers'
    )::name;
    v_schema_owner OID;
    v_schema_owner_name NAME;
    v_schema_owner_is_superuser BOOLEAN;
BEGIN
    -- The read-only preflight rejects this before all mutations. Keep the
    -- boundary-local check so this privileged installer remains fail-closed if
    -- future bootstrap staging changes its call order.
    IF current_user::name = v_migration_role THEN
        RAISE EXCEPTION
            'restore-drill admin bootstrap cannot run as the shared migration role';
    END IF;
    IF NOT COALESCE(
        (SELECT rolsuper FROM pg_roles WHERE rolname = current_user),
        false
    ) THEN
        RAISE EXCEPTION
            'restore-drill admin bootstrap requires a cluster superuser';
    END IF;
    SELECT admin_schema.nspowner, schema_owner.rolname, schema_owner.rolsuper
    INTO v_schema_owner, v_schema_owner_name, v_schema_owner_is_superuser
    FROM pg_namespace AS admin_schema
    JOIN pg_roles AS schema_owner ON schema_owner.oid = admin_schema.nspowner
    WHERE admin_schema.nspname = 'restore_drill_executor_admin';

    IF v_schema_owner IS NULL THEN
        EXECUTE format(
            'CREATE SCHEMA %I AUTHORIZATION %I',
            'restore_drill_executor_admin',
            current_user
        );
    ELSIF NOT COALESCE(v_schema_owner_is_superuser, false) THEN
        RAISE EXCEPTION
            'restore-drill admin schema is not owned by a trusted bootstrap superuser';
    ELSE
        -- A superuser retry may safely assume the previously verified bootstrap
        -- owner. This keeps every retained admin object aligned with the schema
        -- provenance that core_196 independently trusts.
        EXECUTE format('SET ROLE %I', v_schema_owner_name);
    END IF;
END;
$$;

REVOKE ALL PRIVILEGES ON SCHEMA restore_drill_executor_admin FROM PUBLIC;

DO $$
DECLARE
    v_migration_role NAME := COALESCE(
        NULLIF(current_setting('butlers.connecting_user', true), ''),
        'butlers'
    )::name;
    v_bootstrap_owner OID;
    v_bootstrap_owner_is_superuser BOOLEAN;
BEGIN
    SELECT admin_schema.nspowner, bootstrap_owner.rolsuper
    INTO v_bootstrap_owner, v_bootstrap_owner_is_superuser
    FROM pg_namespace AS admin_schema
    JOIN pg_roles AS bootstrap_owner ON bootstrap_owner.oid = admin_schema.nspowner
    WHERE admin_schema.nspname = 'restore_drill_executor_admin';
    IF NOT COALESCE(v_bootstrap_owner_is_superuser, false) THEN
        RAISE EXCEPTION
            'restore-drill admin schema is not owned by a trusted bootstrap superuser';
    END IF;
    EXECUTE format(
        'REVOKE ALL PRIVILEGES ON SCHEMA restore_drill_executor_admin FROM %I',
        v_migration_role
    );
    IF EXISTS (
        SELECT 1
        FROM pg_proc AS admin_function
        JOIN pg_namespace AS admin_schema
            ON admin_schema.oid = admin_function.pronamespace
        WHERE admin_schema.nspname = 'restore_drill_executor_admin'
          AND admin_function.proname IN ('finalize_interface', 'install_interface')
          AND admin_function.pronargs = 0
          AND admin_function.proowner <> v_bootstrap_owner
    ) THEN
        RAISE EXCEPTION
            'restore-drill admin interface function is not owned by the bootstrap role';
    END IF;
END;
$$;

DO $$
DECLARE
    v_bootstrap_owner OID;
    v_table_owner OID;
BEGIN
    SELECT admin_schema.nspowner
    INTO v_bootstrap_owner
    FROM pg_namespace AS admin_schema
    WHERE admin_schema.nspname = 'restore_drill_executor_admin';
    SELECT admin_table.relowner INTO v_table_owner
    FROM pg_class AS admin_table
    JOIN pg_namespace AS admin_schema ON admin_schema.oid = admin_table.relnamespace
    WHERE admin_schema.nspname = 'restore_drill_executor_admin'
      AND admin_table.relname = 'bootstrap_configuration'
      AND admin_table.relkind = 'r';
    IF v_table_owner IS NOT NULL AND v_table_owner <> v_bootstrap_owner THEN
        RAISE EXCEPTION
            'restore-drill bootstrap configuration is not owned by the bootstrap role';
    END IF;
END;
$$;

CREATE TABLE IF NOT EXISTS restore_drill_executor_admin.bootstrap_configuration (
    singleton BOOLEAN PRIMARY KEY DEFAULT true CHECK (singleton),
    migration_role NAME NOT NULL,
    bootstrap_role NAME
);
ALTER TABLE restore_drill_executor_admin.bootstrap_configuration
    ADD COLUMN IF NOT EXISTS bootstrap_role NAME;
UPDATE restore_drill_executor_admin.bootstrap_configuration
SET bootstrap_role = (
    SELECT bootstrap_owner.rolname::name
    FROM pg_namespace AS admin_schema
    JOIN pg_roles AS bootstrap_owner ON bootstrap_owner.oid = admin_schema.nspowner
    WHERE admin_schema.nspname = 'restore_drill_executor_admin'
)
WHERE bootstrap_role IS NULL;
ALTER TABLE restore_drill_executor_admin.bootstrap_configuration
    ALTER COLUMN bootstrap_role SET NOT NULL;
REVOKE ALL PRIVILEGES ON TABLE restore_drill_executor_admin.bootstrap_configuration FROM PUBLIC;

INSERT INTO restore_drill_executor_admin.bootstrap_configuration (
    singleton,
    migration_role,
    bootstrap_role
)
VALUES (
    true,
    COALESCE(NULLIF(current_setting('butlers.connecting_user', true), ''), 'butlers')::name,
    (
        SELECT bootstrap_owner.rolname::name
        FROM pg_namespace AS admin_schema
        JOIN pg_roles AS bootstrap_owner ON bootstrap_owner.oid = admin_schema.nspowner
        WHERE admin_schema.nspname = 'restore_drill_executor_admin'
    )
)
ON CONFLICT (singleton) DO UPDATE SET
    bootstrap_role = EXCLUDED.bootstrap_role;

-- A replay naming a different login must not re-point the pin silently; the opt-in
-- rotation (butlers.rotate_migration_role_from) already moved it before this point.
DO $pin_restore_drill_executor_admin$
BEGIN
    IF EXISTS (
        SELECT FROM restore_drill_executor_admin.bootstrap_configuration
        WHERE singleton
          AND migration_role <> COALESCE(
              NULLIF(current_setting('butlers.connecting_user', true), ''), 'butlers')::name
    ) THEN
        RAISE EXCEPTION 'restore_drill_executor_admin bootstrap configuration differs';
    END IF;
END
$pin_restore_drill_executor_admin$;

-- A public.audit_log trigger runs as the effective user of the INSERT. Keep
-- that user intentionally unable to resolve or write the private authority
-- schema. The private result owner calls this fixed projection writer only
-- after its ledger insert, so a trigger failure rolls the enclosing result
-- transaction back instead of committing a partial truth claim.
CREATE OR REPLACE FUNCTION restore_drill_executor_admin.write_audit_projection(
    p_result TEXT
)
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $audit_projection$
DECLARE
    v_detail TEXT;
BEGIN
    IF p_result IS NULL OR p_result NOT IN ('pass', 'fail') THEN
        RAISE EXCEPTION 'p_result must be pass or fail';
    END IF;

    v_detail := 'restore drill diagnostic withheld';
    INSERT INTO public.audit_log (
        actor,
        action,
        target,
        result,
        error,
        metadata
    )
    VALUES (
        'restore_drill',
        'restore_drill_result',
        'restore_drill',
        p_result,
        CASE WHEN p_result = 'fail' THEN v_detail ELSE NULL END,
        jsonb_build_object(
            'detail', CASE WHEN p_result = 'fail' THEN v_detail ELSE NULL END
        )
    );
END;
$audit_projection$;

ALTER FUNCTION restore_drill_executor_admin.write_audit_projection(TEXT)
    OWNER TO restore_drill_executor_audit_writer;
REVOKE ALL PRIVILEGES ON FUNCTION
    restore_drill_executor_admin.write_audit_projection(TEXT) FROM PUBLIC;

CREATE OR REPLACE FUNCTION restore_drill_executor_admin.finalize_interface()
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_migration_role NAME;
    v_runtime_role NAME;
    v_optional_calendar_role NAME := 'butler_calendar_rw';
    v_bootstrap_owner OID;
    v_executor_owner OID;
    v_audit_writer_owner OID;
    v_audit_writer_function_owner OID;
    v_audit_writer_function_definer BOOLEAN;
    v_relation_owner OID;
    v_sequence_owner OID;
    v_is_due_owner OID;
    v_record_result_owner OID;
    v_latest_result_owner OID;
    v_has_user_trigger BOOLEAN;
    v_is_bootstrap_staged BOOLEAN := false;
    v_is_finalized BOOLEAN := false;
BEGIN
    SELECT migration_role
    INTO v_migration_role
    FROM restore_drill_executor_admin.bootstrap_configuration
    WHERE singleton;

    IF v_migration_role IS NULL THEN
        RAISE EXCEPTION 'restore-drill bootstrap configuration is missing';
    END IF;
    SELECT interface_function.proowner
    INTO v_bootstrap_owner
    FROM pg_proc AS interface_function
    WHERE interface_function.oid =
        'restore_drill_executor_admin.finalize_interface()'::regprocedure;
    SELECT oid
    INTO v_executor_owner
    FROM pg_roles
    WHERE rolname = 'restore_drill_executor_owner';
    SELECT oid
    INTO v_audit_writer_owner
    FROM pg_roles
    WHERE rolname = 'restore_drill_executor_audit_writer';
    SELECT interface_function.proowner, interface_function.prosecdef
    INTO v_audit_writer_function_owner, v_audit_writer_function_definer
    FROM pg_proc AS interface_function
    WHERE interface_function.oid =
        'restore_drill_executor_admin.write_audit_projection(text)'::regprocedure;

    IF v_bootstrap_owner IS NULL OR v_executor_owner IS NULL
       OR v_audit_writer_owner IS NULL
       OR v_audit_writer_function_owner <> v_audit_writer_owner
       OR NOT COALESCE(v_audit_writer_function_definer, false)
       OR to_regclass('restore_drill_executor.restore_drill_results') IS NULL
       OR to_regclass('restore_drill_executor.restore_drill_results_id_seq') IS NULL
       OR to_regprocedure('restore_drill_executor.is_due(integer)') IS NULL
       OR to_regprocedure('restore_drill_executor.record_result(text,text,text,integer)') IS NULL
       OR to_regprocedure('restore_drill_executor.latest_result()') IS NULL THEN
        RAISE EXCEPTION
            'restore-drill authority objects must be created by the fixed bootstrap installer';
    END IF;

    SELECT relation.relowner
    INTO v_relation_owner
    FROM pg_class AS relation
    WHERE relation.oid = 'restore_drill_executor.restore_drill_results'::regclass
      AND relation.relkind = 'r';
    SELECT sequence.relowner
    INTO v_sequence_owner
    FROM pg_class AS sequence
    WHERE sequence.oid = 'restore_drill_executor.restore_drill_results_id_seq'::regclass
      AND sequence.relkind = 'S';
    SELECT interface_function.proowner
    INTO v_is_due_owner
    FROM pg_proc AS interface_function
    WHERE interface_function.oid = 'restore_drill_executor.is_due(integer)'::regprocedure;
    SELECT interface_function.proowner
    INTO v_record_result_owner
    FROM pg_proc AS interface_function
    WHERE interface_function.oid =
        'restore_drill_executor.record_result(text,text,text,integer)'::regprocedure;
    SELECT interface_function.proowner
    INTO v_latest_result_owner
    FROM pg_proc AS interface_function
    WHERE interface_function.oid = 'restore_drill_executor.latest_result()'::regprocedure;
    SELECT EXISTS (
        SELECT 1
        FROM pg_trigger AS trigger_row
        WHERE trigger_row.tgrelid = 'restore_drill_executor.restore_drill_results'::regclass
          AND NOT trigger_row.tgisinternal
    )
    INTO v_has_user_trigger;

    v_is_bootstrap_staged := COALESCE(
        v_relation_owner = v_bootstrap_owner
        AND v_sequence_owner = v_bootstrap_owner
        AND v_is_due_owner = v_bootstrap_owner
        AND v_record_result_owner = v_bootstrap_owner
        AND v_latest_result_owner = v_bootstrap_owner
        AND NOT v_has_user_trigger,
        false
    );
    v_is_finalized := COALESCE(
        v_relation_owner = v_executor_owner
        AND v_sequence_owner = v_executor_owner
        AND v_is_due_owner = v_executor_owner
        AND v_record_result_owner = v_executor_owner
        AND v_latest_result_owner = v_executor_owner
        AND NOT v_has_user_trigger,
        false
    );

    -- Do not bless arbitrary compatible DDL.  Only exact objects made by this
    -- bootstrap owner in install_interface(), or an already-finalized clean
    -- interface, can reach the privilege handoff below.
    IF NOT v_is_bootstrap_staged AND NOT v_is_finalized THEN
        RAISE EXCEPTION 'restore-drill interface ownership is untrusted';
    END IF;

    -- The nested executor functions are created only by install_interface().
    -- Once their exact signatures and trusted ownership have been proved,
    -- privileged bootstrap reruns repair legacy search paths without accepting
    -- arbitrary caller-controlled objects.
    EXECUTE 'ALTER FUNCTION restore_drill_executor.is_due(integer) '
        || 'SET search_path = pg_catalog, pg_temp';
    EXECUTE 'ALTER FUNCTION restore_drill_executor.record_result(text, text, text, integer) '
        || 'SET search_path = pg_catalog, pg_temp';
    EXECUTE 'ALTER FUNCTION restore_drill_executor.latest_result() '
        || 'SET search_path = pg_catalog, pg_temp';

    IF v_is_bootstrap_staged THEN
        EXECUTE 'ALTER TABLE restore_drill_executor.restore_drill_results '
            || 'OWNER TO restore_drill_executor_owner';
        EXECUTE 'ALTER SEQUENCE restore_drill_executor.restore_drill_results_id_seq '
            || 'OWNER TO restore_drill_executor_owner';
        EXECUTE 'ALTER FUNCTION restore_drill_executor.is_due(integer) OWNER TO restore_drill_executor_owner';
        EXECUTE 'ALTER FUNCTION restore_drill_executor.record_result(text, text, text, integer) OWNER TO restore_drill_executor_owner';
        EXECUTE 'ALTER FUNCTION restore_drill_executor.latest_result() OWNER TO restore_drill_executor_owner';
    END IF;
    EXECUTE 'REVOKE ALL PRIVILEGES ON SCHEMA restore_drill_executor FROM PUBLIC';
    EXECUTE 'REVOKE ALL PRIVILEGES ON SCHEMA restore_drill_executor FROM restore_drill_executor';
    EXECUTE 'REVOKE ALL PRIVILEGES ON ALL FUNCTIONS IN SCHEMA restore_drill_executor FROM PUBLIC';
    EXECUTE 'REVOKE ALL PRIVILEGES ON ALL FUNCTIONS IN SCHEMA restore_drill_executor FROM restore_drill_executor';
    EXECUTE 'REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA restore_drill_executor FROM PUBLIC';
    EXECUTE 'REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA restore_drill_executor FROM restore_drill_executor';
    EXECUTE 'REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA restore_drill_executor FROM PUBLIC';
    EXECUTE 'REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA restore_drill_executor FROM restore_drill_executor';
    -- The private result owner must not issue shared-audit DML itself. A
    -- mutable audit trigger therefore never runs with its ledger privileges.
    EXECUTE 'REVOKE ALL PRIVILEGES ON SCHEMA public FROM restore_drill_executor_owner';
    EXECUTE 'REVOKE ALL PRIVILEGES ON TABLE public.audit_log FROM restore_drill_executor_owner';
    EXECUTE 'REVOKE ALL PRIVILEGES ON SEQUENCE public.audit_log_id_seq FROM restore_drill_executor_owner';
    -- The projection writer is a NOLOGIN definer with exactly the audit insert
    -- capability. It cannot create in public or resolve any protected object.
    EXECUTE 'REVOKE CREATE ON SCHEMA public FROM restore_drill_executor_audit_writer';
    EXECUTE 'GRANT USAGE ON SCHEMA public TO restore_drill_executor_audit_writer';
    EXECUTE 'GRANT INSERT ON TABLE public.audit_log TO restore_drill_executor_audit_writer';
    EXECUTE 'GRANT USAGE ON SEQUENCE public.audit_log_id_seq TO restore_drill_executor_audit_writer';
    EXECUTE 'REVOKE ALL PRIVILEGES ON FUNCTION restore_drill_executor_admin.write_audit_projection(text) FROM PUBLIC';
    EXECUTE format(
        'REVOKE ALL PRIVILEGES ON FUNCTION restore_drill_executor_admin.write_audit_projection(text) FROM %I',
        v_migration_role
    );
    EXECUTE 'REVOKE ALL PRIVILEGES ON FUNCTION restore_drill_executor_admin.write_audit_projection(text) FROM restore_drill_executor';
    EXECUTE 'GRANT USAGE ON SCHEMA restore_drill_executor_admin TO restore_drill_executor_owner';
    EXECUTE 'GRANT EXECUTE ON FUNCTION restore_drill_executor_admin.write_audit_projection(text) TO restore_drill_executor_owner';
    EXECUTE format('REVOKE ALL PRIVILEGES ON SCHEMA restore_drill_executor FROM %I', v_migration_role);
    EXECUTE format(
        'REVOKE ALL PRIVILEGES ON ALL FUNCTIONS IN SCHEMA restore_drill_executor FROM %I',
        v_migration_role
    );
    EXECUTE format(
        'REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA restore_drill_executor FROM %I',
        v_migration_role
    );
    EXECUTE format(
        'REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA restore_drill_executor FROM %I',
        v_migration_role
    );
    FOREACH v_runtime_role IN ARRAY ARRAY[
        'butler_chronicler_rw',
        'butler_concierge_rw',
        'butler_education_rw',
        'butler_finance_rw',
        'butler_general_rw',
        'butler_health_rw',
        'butler_home_rw',
        'butler_lifestyle_rw',
        'butler_messenger_rw',
        'butler_qa_rw',
        'butler_relationship_rw',
        'butler_switchboard_rw',
        'butler_travel_rw',
        'connector_writer'
    ]::name[] LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = v_runtime_role) THEN
            EXECUTE format(
                'REVOKE ALL PRIVILEGES ON SCHEMA restore_drill_executor FROM %I',
                v_runtime_role
            );
            EXECUTE format(
                'REVOKE ALL PRIVILEGES ON TABLE restore_drill_executor.restore_drill_results FROM %I',
                v_runtime_role
            );
            EXECUTE format(
                'REVOKE ALL PRIVILEGES ON SEQUENCE restore_drill_executor.restore_drill_results_id_seq FROM %I',
                v_runtime_role
            );
        END IF;
    END LOOP;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = v_optional_calendar_role) THEN
        EXECUTE format(
            'REVOKE ALL PRIVILEGES ON SCHEMA restore_drill_executor FROM %I',
            v_optional_calendar_role
        );
        EXECUTE format(
            'REVOKE ALL PRIVILEGES ON TABLE restore_drill_executor.restore_drill_results FROM %I',
            v_optional_calendar_role
        );
        EXECUTE format(
            'REVOKE ALL PRIVILEGES ON SEQUENCE restore_drill_executor.restore_drill_results_id_seq FROM %I',
            v_optional_calendar_role
        );
    END IF;
    EXECUTE 'GRANT USAGE ON SCHEMA restore_drill_executor TO restore_drill_executor';
    EXECUTE 'GRANT EXECUTE ON FUNCTION restore_drill_executor.is_due(integer) TO restore_drill_executor';
    EXECUTE 'GRANT EXECUTE ON FUNCTION restore_drill_executor.record_result(text, text, text, integer) TO restore_drill_executor';
    EXECUTE format('GRANT USAGE ON SCHEMA restore_drill_executor TO %I', v_migration_role);
    EXECUTE format(
        'GRANT EXECUTE ON FUNCTION restore_drill_executor.latest_result() TO %I',
        v_migration_role
    );
    EXECUTE format(
        'REVOKE EXECUTE ON FUNCTION restore_drill_executor_admin.finalize_interface() FROM %I',
        v_migration_role
    );
    EXECUTE format(
        'REVOKE EXECUTE ON FUNCTION restore_drill_executor_admin.install_interface() FROM %I',
        v_migration_role
    );
    EXECUTE format('REVOKE USAGE ON SCHEMA restore_drill_executor_admin FROM %I', v_migration_role);
END;
$$;

CREATE OR REPLACE FUNCTION restore_drill_executor_admin.install_interface()
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $installer$
BEGIN
    -- The installer has no caller-controlled object names or DDL input.  A
    -- pre-existing relation or canonical signature is always an untrusted
    -- state, rather than a shape to validate or repair.
    IF to_regclass('restore_drill_executor.restore_drill_results') IS NOT NULL
       OR to_regprocedure('restore_drill_executor.is_due(integer)') IS NOT NULL
       OR to_regprocedure('restore_drill_executor.record_result(text,text,text,integer)') IS NOT NULL
       OR to_regprocedure('restore_drill_executor.latest_result()') IS NOT NULL THEN
        RAISE EXCEPTION
            'restore-drill authority interface must be absent before fixed bootstrap installation';
    END IF;

    CREATE TABLE restore_drill_executor.restore_drill_results (
        id BIGSERIAL PRIMARY KEY,
        recorded_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
        result TEXT NOT NULL CHECK (result IN ('pass', 'fail')),
        detail TEXT
    );

    CREATE FUNCTION restore_drill_executor.is_due(
        p_interval_seconds INTEGER
    )
    RETURNS BOOLEAN
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
    AS $is_due$
    DECLARE
        v_last_recorded_at TIMESTAMPTZ;
    BEGIN
        IF p_interval_seconds IS NULL OR p_interval_seconds <= 0 THEN
            RAISE EXCEPTION 'p_interval_seconds must be positive';
        END IF;

        SELECT max(recorded_at)
        INTO v_last_recorded_at
        FROM restore_drill_executor.restore_drill_results;

        RETURN v_last_recorded_at IS NULL
            OR v_last_recorded_at <= clock_timestamp()
                - make_interval(secs => p_interval_seconds);
    END;
    $is_due$;

    CREATE FUNCTION restore_drill_executor.record_result(
        p_backup_name TEXT,
        p_result TEXT,
        p_detail TEXT,
        p_table_count INTEGER
    )
    RETURNS BIGINT
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
    AS $record_result$
    DECLARE
        v_result_id BIGINT;
        v_detail TEXT;
    BEGIN
        IF p_result IS NULL OR p_result NOT IN ('pass', 'fail') THEN
            RAISE EXCEPTION 'p_result must be pass or fail';
        END IF;

        -- Keep the deployed four-argument ABI, but every caller-controlled
        -- compatibility input except p_result is inert at this final boundary.
        v_detail := 'restore drill diagnostic withheld';

        INSERT INTO restore_drill_executor.restore_drill_results (
            result,
            detail
        )
        VALUES (
            p_result,
            CASE WHEN p_result = 'fail' THEN v_detail ELSE NULL END
        )
        RETURNING id INTO v_result_id;

        -- Public audit is fixed telemetry, never a result authority. Its
        -- purpose-bound definer has no private-ledger privileges, so a hostile
        -- public trigger can at most fail this transaction (safe availability
        -- denial); it cannot manufacture or modify authoritative results.
        PERFORM restore_drill_executor_admin.write_audit_projection(p_result);

        RETURN v_result_id;
    END;
    $record_result$;

    CREATE FUNCTION restore_drill_executor.latest_result()
    RETURNS TABLE (
        checked_at TIMESTAMPTZ,
        result TEXT,
        detail TEXT
    )
    LANGUAGE sql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
    AS $latest_result$
        SELECT recorded_at, result, detail
        FROM restore_drill_executor.restore_drill_results
        ORDER BY recorded_at DESC, id DESC
        LIMIT 1
    $latest_result$;

    PERFORM restore_drill_executor_admin.finalize_interface();
END;
$installer$;

REVOKE ALL PRIVILEGES ON FUNCTION restore_drill_executor_admin.finalize_interface() FROM PUBLIC;
REVOKE ALL PRIVILEGES ON FUNCTION restore_drill_executor_admin.install_interface() FROM PUBLIC;

DO $$
DECLARE
    _migration_user TEXT := COALESCE(NULLIF(current_setting('butlers.connecting_user', true), ''), 'butlers');
BEGIN
    -- Repair legacy grants before inspecting any interface object.  Shared
    -- users receive no protected-schema CREATE and no finalizer execution.
    EXECUTE format('REVOKE ALL PRIVILEGES ON SCHEMA restore_drill_executor FROM %I', _migration_user);
    EXECUTE format('REVOKE ALL PRIVILEGES ON SCHEMA restore_drill_executor_admin FROM %I', _migration_user);
    EXECUTE format(
        'REVOKE EXECUTE ON FUNCTION restore_drill_executor_admin.finalize_interface() FROM %I',
        _migration_user
    );
    EXECUTE format(
        'REVOKE EXECUTE ON FUNCTION restore_drill_executor_admin.install_interface() FROM %I',
        _migration_user
    );
END;
$$;

-- Keep the legacy-grant revocation in its own committed statement.  If a
-- poisoned authority object makes the next finalization fail, that failure
-- must not roll this repair back and leave a shared caller able to retry it.
DO $$
DECLARE
    _migration_user TEXT := COALESCE(NULLIF(current_setting('butlers.connecting_user', true), ''), 'butlers');
BEGIN
    IF to_regclass('restore_drill_executor.restore_drill_results') IS NOT NULL
       OR to_regprocedure('restore_drill_executor.is_due(integer)') IS NOT NULL
       OR to_regprocedure('restore_drill_executor.record_result(text,text,text,integer)') IS NOT NULL
       OR to_regprocedure('restore_drill_executor.latest_result()') IS NOT NULL THEN
        PERFORM restore_drill_executor_admin.finalize_interface();
    ELSE
        EXECUTE format('GRANT USAGE ON SCHEMA restore_drill_executor TO %I', _migration_user);
        EXECUTE format('GRANT USAGE ON SCHEMA restore_drill_executor_admin TO %I', _migration_user);
        EXECUTE format(
            'GRANT EXECUTE ON FUNCTION restore_drill_executor_admin.install_interface() TO %I',
            _migration_user
        );
    END IF;
END;
$$;

-- ── Canonical DND generation guard bootstrap boundary ──────────────────────
--
-- ``public.user_context`` is an existing shared-awareness table, but DND now
-- carries a safety-critical generation/replay boundary.  The ordinary Alembic
-- login must never create or take ownership of that boundary.  This
-- cluster-superuser bootstrap exposes fixed no-argument installer, finalizer,
-- and restricted rollback operations; core_197 can only catalog-validate and
-- invoke them. The installer rejects partial or familiar-looking authority
-- objects rather than adopting them, while rollback accepts only an unused
-- generation boundary before restoring the pre-guard handoff.

DO $$
DECLARE
    v_migration_role NAME := COALESCE(
        NULLIF(current_setting('butlers.connecting_user', true), ''),
        'butlers'
    )::name;
    v_schema_owner NAME;
    v_schema_owner_is_superuser BOOLEAN;
BEGIN
    IF current_user::name = v_migration_role THEN
        RAISE EXCEPTION
            'DND generation admin bootstrap cannot run as the shared migration role';
    END IF;
    IF v_migration_role IN ('butler_general_rw', 'butler_switchboard_rw') THEN
        RAISE EXCEPTION
            'DND generation bootstrap requires a migration role distinct from canonical DND writers';
    END IF;
    IF NOT COALESCE(
        (SELECT rolsuper FROM pg_roles WHERE rolname = current_user),
        false
    ) THEN
        RAISE EXCEPTION
            'DND generation admin bootstrap requires a cluster superuser';
    END IF;

    SELECT owner_role.rolname, owner_role.rolsuper
    INTO v_schema_owner, v_schema_owner_is_superuser
    FROM pg_namespace AS admin_schema
    JOIN pg_roles AS owner_role ON owner_role.oid = admin_schema.nspowner
    WHERE admin_schema.nspname = 'dnd_generation_admin';

    IF v_schema_owner IS NULL THEN
        EXECUTE format('CREATE SCHEMA %I AUTHORIZATION %I', 'dnd_generation_admin', current_user);
    ELSIF NOT COALESCE(v_schema_owner_is_superuser, false) THEN
        RAISE EXCEPTION
            'DND generation admin schema is not owned by a trusted bootstrap superuser';
    ELSE
        -- A retry can be run by another superuser.  Keep all retained admin
        -- objects owned by the already-proven schema owner.
        EXECUTE format('SET ROLE %I', v_schema_owner);
    END IF;
END;
$$;

REVOKE ALL PRIVILEGES ON SCHEMA dnd_generation_admin FROM PUBLIC;

DO $$
DECLARE
    v_migration_role NAME := COALESCE(
        NULLIF(current_setting('butlers.connecting_user', true), ''),
        'butlers'
    )::name;
    v_bootstrap_owner OID;
    v_bootstrap_owner_is_superuser BOOLEAN;
BEGIN
    SELECT admin_schema.nspowner, bootstrap_owner.rolsuper
    INTO v_bootstrap_owner, v_bootstrap_owner_is_superuser
    FROM pg_namespace AS admin_schema
    JOIN pg_roles AS bootstrap_owner ON bootstrap_owner.oid = admin_schema.nspowner
    WHERE admin_schema.nspname = 'dnd_generation_admin';
    IF NOT COALESCE(v_bootstrap_owner_is_superuser, false) THEN
        RAISE EXCEPTION
            'DND generation admin schema is not owned by a trusted bootstrap superuser';
    END IF;
    EXECUTE format('REVOKE ALL PRIVILEGES ON SCHEMA dnd_generation_admin FROM %I', v_migration_role);
    IF EXISTS (
        SELECT 1
        FROM pg_proc AS admin_function
        JOIN pg_namespace AS admin_schema
            ON admin_schema.oid = admin_function.pronamespace
        WHERE admin_schema.nspname = 'dnd_generation_admin'
          AND admin_function.proname IN (
              'finalize_interface',
              'install_interface',
              'install_private_mutation',
              'rollback_interface',
              'install_backup_interface'
          )
          AND admin_function.pronargs = 0
          AND admin_function.proowner <> v_bootstrap_owner
    ) THEN
        RAISE EXCEPTION
            'DND generation admin interface function is not owned by the bootstrap role';
    END IF;
END;
$$;

DO $$
DECLARE
    v_owner OID;
    v_valid BOOLEAN;
BEGIN
    SELECT oid INTO v_owner FROM pg_roles WHERE rolname = 'dnd_generation_owner';
    IF v_owner IS NULL THEN
        CREATE ROLE dnd_generation_owner
            NOLOGIN NOINHERIT NOSUPERUSER NOCREATEROLE NOCREATEDB NOREPLICATION NOBYPASSRLS;
    ELSE
        SELECT NOT rolcanlogin
               AND NOT rolinherit
               AND NOT rolsuper
               AND NOT rolcreaterole
               AND NOT rolcreatedb
               AND NOT rolreplication
               AND NOT rolbypassrls
               AND NOT EXISTS (
                    SELECT 1
                    FROM pg_auth_members
                    WHERE roleid = v_owner OR member = v_owner
               )
        INTO v_valid
        FROM pg_roles
        WHERE oid = v_owner;
        IF NOT COALESCE(v_valid, false) THEN
            RAISE EXCEPTION
                'DND generation owner role is untrusted or has runtime membership';
        END IF;
    END IF;
END;
$$;

DO $$
DECLARE
    v_bootstrap_owner OID;
    v_existing_owner OID;
BEGIN
    SELECT nspowner INTO v_bootstrap_owner
    FROM pg_namespace
    WHERE nspname = 'dnd_generation_admin';
    SELECT relowner INTO v_existing_owner
    FROM pg_class AS relation
    JOIN pg_namespace AS admin_schema ON admin_schema.oid = relation.relnamespace
    WHERE admin_schema.nspname = 'dnd_generation_admin'
      AND relation.relname = 'bootstrap_configuration'
      AND relation.relkind = 'r';
    IF v_existing_owner IS NOT NULL AND v_existing_owner <> v_bootstrap_owner THEN
        RAISE EXCEPTION
            'DND generation bootstrap configuration is not owned by the bootstrap role';
    END IF;
END;
$$;

CREATE TABLE IF NOT EXISTS dnd_generation_admin.bootstrap_configuration (
    singleton BOOLEAN PRIMARY KEY DEFAULT true CHECK (singleton),
    migration_role NAME NOT NULL,
    bootstrap_role NAME NOT NULL
);
REVOKE ALL PRIVILEGES ON TABLE dnd_generation_admin.bootstrap_configuration FROM PUBLIC;

DO $$
DECLARE
    v_migration_role NAME := COALESCE(
        NULLIF(current_setting('butlers.connecting_user', true), ''),
        'butlers'
    )::name;
BEGIN
    EXECUTE format(
        'REVOKE ALL PRIVILEGES ON TABLE dnd_generation_admin.bootstrap_configuration FROM %I',
        v_migration_role
    );
END;
$$;

INSERT INTO dnd_generation_admin.bootstrap_configuration (
    singleton,
    migration_role,
    bootstrap_role
)
VALUES (
    true,
    COALESCE(NULLIF(current_setting('butlers.connecting_user', true), ''), 'butlers')::name,
    (
        SELECT bootstrap_owner.rolname::name
        FROM pg_namespace AS admin_schema
        JOIN pg_roles AS bootstrap_owner ON bootstrap_owner.oid = admin_schema.nspowner
        WHERE admin_schema.nspname = 'dnd_generation_admin'
    )
)
ON CONFLICT (singleton) DO UPDATE SET
    bootstrap_role = EXCLUDED.bootstrap_role;

-- A replay naming a different login must not re-point the pin silently; the opt-in
-- rotation (butlers.rotate_migration_role_from) already moved it before this point.
DO $pin_dnd_generation_admin$
BEGIN
    IF EXISTS (
        SELECT FROM dnd_generation_admin.bootstrap_configuration
        WHERE singleton
          AND migration_role <> COALESCE(
              NULLIF(current_setting('butlers.connecting_user', true), ''), 'butlers')::name
    ) THEN
        RAISE EXCEPTION 'dnd_generation_admin bootstrap configuration differs';
    END IF;
END
$pin_dnd_generation_admin$;

-- Single source of truth for dnd_generation_private.mutate's body.
--
-- mutate is created once by install_interface, which never re-runs on an
-- installed database, so finalize_interface adopts this definition on every
-- init-db rerun (the bu-jxelx runtime-attention precedent).  A fresh bootstrap
-- and an already-installed database therefore cannot drift apart, and the
-- definer's pinned search_path always meets a body that needs nothing outside
-- pg_catalog: the built-in sha256(bytea) replaces pgcrypto's digest(), which
-- lives in public (bu-mzm3su.1).  encode(sha256(x), 'hex') is byte-identical
-- to encode(digest(x, 'sha256'), 'hex'), so stored replay fingerprints stay
-- valid.  CREATE OR REPLACE preserves the function's OID, owner, and ACL.
CREATE OR REPLACE FUNCTION dnd_generation_admin.install_private_mutation()
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $dnd_install_private_mutation$
BEGIN
    CREATE OR REPLACE FUNCTION dnd_generation_private.mutate(
        p_mutation_id UUID,
        p_writer TEXT,
        p_operation TEXT,
        p_requested_expires_at TIMESTAMPTZ,
        p_value TEXT,
        p_confidence REAL,
        p_metadata JSONB
    )
    RETURNS TABLE (
        mutation_id UUID,
        generation BIGINT,
        writer TEXT,
        operation TEXT,
        correlation TEXT,
        requested_expires_at TIMESTAMPTZ,
        effective_expires_at TIMESTAMPTZ,
        committed_at TIMESTAMPTZ
    )
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
    AS $dnd_private$
    DECLARE
        v_active_role TEXT := NULLIF(current_setting('role', true), 'none');
        v_effective_writer TEXT;
        v_now TIMESTAMPTZ;
        v_effective_expires_at TIMESTAMPTZ;
        v_guard_generation BIGINT;
        v_existing public.dnd_generation_mutations%ROWTYPE;
        v_has_existing BOOLEAN := false;
        v_correlation TEXT;
        v_requested_expiry_canonical TEXT;
        v_effective_expiry_canonical TEXT;
        v_confidence_canonical TEXT;
        v_value_normalized TEXT;
        v_value_digest TEXT;
        v_metadata_digest TEXT;
        v_fingerprint TEXT;
    BEGIN
        IF v_active_role = 'butler_general_rw' THEN
            v_effective_writer := 'general';
        ELSIF v_active_role = 'butler_switchboard_rw' THEN
            v_effective_writer := 'switchboard';
        ELSE
            RAISE EXCEPTION 'DND mutation requires an active canonical runtime role';
        END IF;
        IF p_writer IS DISTINCT FROM v_effective_writer THEN
            RAISE EXCEPTION 'DND writer does not match the active runtime role';
        END IF;
        IF p_mutation_id IS NULL THEN
            RAISE EXCEPTION 'DND mutation requires stable mutation_id';
        END IF;
        v_correlation := 'dnd-action:' || p_mutation_id::text;
        IF p_operation NOT IN ('set', 'clear') THEN
            RAISE EXCEPTION 'DND operation must be set or clear';
        END IF;
        IF p_operation = 'clear'
           AND (p_requested_expires_at IS NOT NULL OR p_value IS NOT NULL
                OR p_confidence IS NOT NULL OR p_metadata IS NOT NULL) THEN
            RAISE EXCEPTION 'DND clear cannot carry set payload fields';
        END IF;
        IF p_operation = 'set'
           AND (p_confidence IS NULL OR p_confidence < 0.0 OR p_confidence > 1.0) THEN
            RAISE EXCEPTION 'DND confidence must be in [0, 1]';
        END IF;

        SELECT guard.generation INTO v_guard_generation
        FROM public.dnd_generation_guard AS guard
        WHERE guard.guard_id = 1
        FOR UPDATE;
        IF v_guard_generation IS NULL OR v_guard_generation < 0 THEN
            RAISE EXCEPTION 'DND generation guard is missing or invalid';
        END IF;

        SELECT * INTO v_existing
        FROM public.dnd_generation_mutations AS receipt
        WHERE receipt.mutation_id = p_mutation_id;
        v_has_existing := FOUND;

        IF v_has_existing THEN
            IF v_existing.semantic_fingerprint_version <> 1
               OR v_existing.semantic_fingerprint IS NULL
               OR (v_existing.operation = 'set' AND v_existing.effective_expires_at IS NULL)
               OR (v_existing.operation = 'clear'
                   AND (v_existing.requested_expires_at IS NOT NULL
                        OR v_existing.effective_expires_at IS NOT NULL)) THEN
                RAISE EXCEPTION 'replay_identity_unprovable';
            END IF;
            v_effective_expires_at := v_existing.effective_expires_at;
        ELSE
            v_now := clock_timestamp();
            IF p_operation = 'set' THEN
                v_effective_expires_at := LEAST(
                    COALESCE(p_requested_expires_at, v_now + interval '2 hours'),
                    v_now + interval '24 hours'
                );
            ELSE
                v_effective_expires_at := NULL;
            END IF;
        END IF;

        v_requested_expiry_canonical := CASE
            WHEN p_requested_expires_at IS NULL THEN NULL
            ELSE to_char(
                p_requested_expires_at AT TIME ZONE 'UTC',
                'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'
            )
        END;
        v_effective_expiry_canonical := CASE
            WHEN v_effective_expires_at IS NULL THEN NULL
            ELSE to_char(
                v_effective_expires_at AT TIME ZONE 'UTC',
                'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'
            )
        END;
        v_confidence_canonical := CASE
            WHEN p_confidence IS NULL THEN NULL
            ELSE encode(float4send(p_confidence), 'hex')
        END;
        v_value_normalized := CASE
            WHEN p_value IS NULL THEN NULL
            ELSE "normalize"(p_value, 'NFC')
        END;
        v_value_digest := CASE
            WHEN v_value_normalized IS NULL THEN encode(
                sha256(convert_to('dnd-value:null', 'UTF8')), 'hex'
            )
            ELSE encode(
                sha256(
                    convert_to('dnd-value:string:' || v_value_normalized, 'UTF8')
                ),
                'hex'
            )
        END;
        v_metadata_digest := encode(
            sha256(
                convert_to(
                    CASE
                        WHEN p_metadata IS NULL THEN 'dnd-metadata:absent'
                        ELSE 'dnd-metadata:json:'
                            || dnd_generation_private.canonical_json(p_metadata)
                    END,
                    'UTF8'
                )
            ),
            'hex'
        );
        v_fingerprint := encode(
            sha256(
                convert_to(
                    dnd_generation_private.canonical_json(
                        jsonb_build_object(
                            'protocol', 'context.dnd.mutate.v1',
                            'signal_type', 'dnd',
                            'writer', v_effective_writer,
                            'set_by_butler', v_effective_writer,
                            'operation', p_operation,
                            'correlation', v_correlation,
                            'requested_expires_at', v_requested_expiry_canonical,
                            'effective_expires_at', v_effective_expiry_canonical,
                            'confidence_float4', v_confidence_canonical,
                            'value_digest', v_value_digest,
                            'metadata_digest', v_metadata_digest
                        )
                    ),
                    'UTF8'
                )
            ),
            'hex'
        );

        IF v_has_existing THEN
            IF v_existing.writer IS DISTINCT FROM v_effective_writer
               OR v_existing.operation IS DISTINCT FROM p_operation
               OR v_existing.correlation IS DISTINCT FROM v_correlation
               OR v_existing.semantic_fingerprint IS DISTINCT FROM v_fingerprint THEN
                RAISE EXCEPTION 'idempotency_conflict';
            END IF;
            RETURN QUERY
            SELECT v_existing.mutation_id, v_existing.generation, v_existing.writer,
                   v_existing.operation, v_existing.correlation,
                   v_existing.requested_expires_at, v_existing.effective_expires_at,
                   v_existing.committed_at;
            RETURN;
        END IF;

        IF v_guard_generation = 9223372036854775807 THEN
            RAISE EXCEPTION 'DND generation is exhausted';
        END IF;
        IF v_now IS NULL THEN
            v_now := clock_timestamp();
        END IF;

        IF p_operation = 'set' THEN
            INSERT INTO public.user_context (
                id, signal_type, value, set_by_butler, set_at, expires_at, confidence,
                metadata, superseded_at
            )
            VALUES (
                gen_random_uuid(), 'dnd', p_value, v_effective_writer, v_now, v_effective_expires_at,
                p_confidence, p_metadata, NULL
            )
            ON CONFLICT (signal_type, set_by_butler) DO UPDATE
                SET value = EXCLUDED.value,
                    set_at = EXCLUDED.set_at,
                    expires_at = EXCLUDED.expires_at,
                    confidence = EXCLUDED.confidence,
                    metadata = EXCLUDED.metadata,
                    superseded_at = NULL;
        ELSE
            UPDATE public.user_context
            SET superseded_at = v_now
            WHERE signal_type = 'dnd'
              AND set_by_butler = v_effective_writer
              AND superseded_at IS NULL;
        END IF;

        UPDATE public.dnd_generation_guard AS guard
        SET generation = guard.generation + 1,
            updated_at = v_now
        WHERE guard.guard_id = 1
        RETURNING guard.generation INTO v_guard_generation;

        INSERT INTO public.dnd_generation_mutations (
            mutation_id, generation, writer, operation, correlation,
            requested_expires_at, effective_expires_at,
            semantic_fingerprint_version, semantic_fingerprint, committed_at
        )
        VALUES (
            p_mutation_id, v_guard_generation, v_effective_writer, p_operation,
            v_correlation, p_requested_expires_at, v_effective_expires_at,
            1, v_fingerprint, v_now
        );

        RETURN QUERY
        SELECT p_mutation_id, v_guard_generation, v_effective_writer, p_operation,
               v_correlation, p_requested_expires_at, v_effective_expires_at,
               v_now;
    END;
    $dnd_private$;
END;
$dnd_install_private_mutation$;

REVOKE ALL PRIVILEGES ON FUNCTION dnd_generation_admin.install_private_mutation() FROM PUBLIC;

-- Private-history backup interface (bu-cew60z). Installed only by the
-- finalizer above/below, never by the migration login. See
-- docs/operations/backup-restore.md "Private history export".
CREATE OR REPLACE FUNCTION dnd_generation_admin.install_backup_interface()
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $dnd_backup_installer$
DECLARE
    v_role NAME;
    v_oid OID;
    v_dnd_owner OID;
BEGIN
    SELECT oid INTO v_dnd_owner FROM pg_roles WHERE rolname = 'dnd_generation_owner';
    IF v_dnd_owner IS NULL
       OR to_regclass('public.dnd_generation_guard') IS NULL
       OR to_regclass('public.dnd_generation_mutations') IS NULL
       OR to_regclass('public.user_context') IS NULL THEN
        RAISE EXCEPTION 'DND backup interface requires the finalized DND relations';
    END IF;

    -- Both roles are inert: NOLOGIN, no memberships either way, no credential.
    -- Granting LOGIN or a membership edge is the owner's activation act.
    FOREACH v_role IN ARRAY ARRAY['butlers_backup_export', 'butlers_backup_restore']::name[] LOOP
        SELECT oid INTO v_oid FROM pg_roles WHERE rolname = v_role;
        IF v_oid IS NULL THEN
            EXECUTE format(
                'CREATE ROLE %I NOLOGIN NOINHERIT NOSUPERUSER NOCREATEROLE NOCREATEDB NOREPLICATION NOBYPASSRLS',
                v_role
            );
        ELSIF NOT EXISTS (
            SELECT 1 FROM pg_roles
            WHERE oid = v_oid
              AND NOT rolcanlogin AND NOT rolinherit AND NOT rolsuper
              AND NOT rolcreaterole AND NOT rolcreatedb AND NOT rolreplication
              AND NOT rolbypassrls
              AND NOT EXISTS (SELECT 1 FROM pg_auth_members
                              WHERE roleid = v_oid OR member = v_oid)
              AND NOT EXISTS (SELECT 1 FROM pg_authid
                              WHERE oid = v_oid AND rolpassword IS NOT NULL)
        ) THEN
            RAISE EXCEPTION 'DND backup role % is untrusted', v_role;
        END IF;
    END LOOP;

    -- Never adopt migration/runtime-owned lookalikes: replacing a function
    -- preserves its ACL, and transferring its owner would elevate those grants.
    -- Correct owner-created objects may be refreshed, with only the fixed
    -- capability grants and no grant options or third-party schema creation.
    IF EXISTS (
        SELECT 1 FROM pg_namespace n
        WHERE n.nspname = 'dnd_generation_backup' AND (
            n.nspowner <> v_dnd_owner OR EXISTS (
                SELECT 1 FROM aclexplode(COALESCE(n.nspacl, acldefault('n', n.nspowner))) a
                WHERE a.is_grantable OR NOT (
                    a.grantee = v_dnd_owner OR
                    (a.grantee IN ('butlers_backup_export'::regrole,
                                   'butlers_backup_restore'::regrole)
                     AND a.privilege_type = 'USAGE')
                )
            )
        )
    ) OR EXISTS (
        SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname = 'dnd_generation_backup' AND (
            p.proowner <> v_dnd_owner OR NOT (
                (p.proname IN ('export_v1', 'export_schema_v1') AND p.pronargs = 0) OR
                (p.proname = 'restore_v1' AND p.proargtypes = '3802'::oidvector)
            ) OR EXISTS (
                SELECT 1 FROM aclexplode(COALESCE(p.proacl, acldefault('f', p.proowner))) a
                WHERE a.is_grantable OR NOT (
                    a.grantee = v_dnd_owner OR
                    (a.grantee = CASE p.proname
                         WHEN 'export_v1' THEN 'butlers_backup_export'::regrole
                         WHEN 'export_schema_v1' THEN 'butlers_backup_export'::regrole
                         WHEN 'restore_v1' THEN 'butlers_backup_restore'::regrole END
                     AND a.privilege_type = 'EXECUTE')
                )
            )
        )
    ) THEN
        RAISE EXCEPTION 'DND backup schema or function authority is untrusted';
    END IF;

    CREATE SCHEMA IF NOT EXISTS dnd_generation_backup AUTHORIZATION dnd_generation_owner;

    CREATE OR REPLACE FUNCTION dnd_generation_backup.export_v1()
    RETURNS TABLE (ordinal INTEGER, relation_name TEXT, payload JSONB)
    LANGUAGE sql
    STABLE
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
    SET row_security = on
    AS $dnd_export$
        SELECT 1, 'dnd_generation_mutations'::text, to_jsonb(m)
          FROM public.dnd_generation_mutations AS m
        UNION ALL
        SELECT 2, 'dnd_generation_guard'::text, to_jsonb(g)
          FROM public.dnd_generation_guard AS g
        UNION ALL
        SELECT 3, 'user_context'::text, to_jsonb(c)
          FROM public.user_context AS c
         WHERE c.signal_type = 'dnd'
    $dnd_export$;

    -- pg_dump cannot even LOCK the two omitted tables as the ordinary login.
    -- Export their actual fixed catalog definition through the same read-only
    -- capability instead. This is not an arbitrary relation/DDL export API.
    CREATE OR REPLACE FUNCTION dnd_generation_backup.export_schema_v1()
    RETURNS SETOF text
    LANGUAGE plpgsql
    STABLE
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
    SET row_security = on
    AS $dnd_schema$
    DECLARE
        v_name text;
        v_relation regclass;
        v_owner oid;
        v_columns text;
        v_item record;
        v_roles text;
    BEGIN
        FOREACH v_name IN ARRAY ARRAY['dnd_generation_mutations', 'user_context'] LOOP
            v_relation := to_regclass(format('public.%I', v_name));
            SELECT relowner INTO v_owner FROM pg_class
             WHERE oid = v_relation AND relkind = 'r' AND NOT relispartition;
            IF v_owner IS DISTINCT FROM to_regrole('dnd_generation_owner')::oid
               OR (SELECT count(*) FROM pg_attribute WHERE attrelid = v_relation
                   AND attnum > 0 AND NOT attisdropped) <>
                    (CASE v_name WHEN 'user_context' THEN 9 ELSE 10 END)
               OR (SELECT array_agg(attname::text ORDER BY attnum) FROM pg_attribute
                   WHERE attrelid=v_relation AND attnum>0 AND NOT attisdropped) IS DISTINCT FROM
                    (CASE v_name WHEN 'user_context' THEN
                        ARRAY['id','signal_type','value','set_by_butler','set_at','expires_at',
                              'confidence','metadata','superseded_at']
                    ELSE ARRAY['mutation_id','generation','writer','operation','correlation',
                               'requested_expires_at','effective_expires_at',
                               'semantic_fingerprint_version','semantic_fingerprint','committed_at'] END)
               OR (SELECT array_agg(atttypid ORDER BY attnum) FROM pg_attribute
                   WHERE attrelid=v_relation AND attnum>0 AND NOT attisdropped) IS DISTINCT FROM
                    (CASE v_name WHEN 'user_context' THEN
                        ARRAY[2950,25,25,25,1184,1184,700,3802,1184]::oid[]
                    ELSE ARRAY[2950,20,25,25,25,1184,1184,21,25,1184]::oid[] END)
               OR NOT EXISTS (SELECT 1 FROM pg_class WHERE oid=v_relation
                   AND relrowsecurity=(v_name='user_context')
                   AND relforcerowsecurity=(v_name='user_context'))
               OR EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = v_relation
                   AND attnum > 0 AND (attisdropped OR attidentity <> ''
                                      OR attgenerated <> '' OR attacl IS NOT NULL
                                      OR attcollation NOT IN (0,100)))
               OR (SELECT count(*) FROM pg_constraint WHERE conrelid=v_relation) <>
                    (CASE v_name WHEN 'user_context' THEN 3 ELSE 6 END)
               OR (SELECT count(*) FROM pg_index WHERE indrelid=v_relation) <>
                    (CASE v_name WHEN 'user_context' THEN 3 ELSE 2 END)
               OR EXISTS (SELECT 1 FROM pg_index WHERE indrelid=v_relation AND indexprs IS NOT NULL)
               OR EXISTS (SELECT 1 FROM pg_inherits
                          WHERE inhrelid = v_relation OR inhparent = v_relation)
               OR EXISTS (SELECT 1 FROM pg_trigger WHERE tgrelid = v_relation AND NOT tgisinternal)
               OR EXISTS (SELECT 1 FROM pg_rewrite WHERE ev_class = v_relation)
               OR EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = v_relation
                          AND contype NOT IN ('p', 'u', 'c'))
               OR EXISTS (SELECT 1 FROM pg_policy WHERE polrelid = v_relation AND
                    (v_name <> 'user_context' OR polname NOT IN
                       ('dnd_user_context_select', 'dnd_user_context_insert',
                        'dnd_user_context_update', 'dnd_user_context_delete')))
               OR (SELECT count(*) FROM pg_policy WHERE polrelid = v_relation) <>
                    (CASE v_name WHEN 'user_context' THEN 4 ELSE 0 END)
            THEN
                RAISE EXCEPTION 'DND schema export requires the supported canonical relations';
            END IF;
            -- Referenced expression functions/operators must be built-ins.
            -- There is no export of arbitrary dependency code or extra tables.
            IF EXISTS (
                SELECT 1 FROM pg_depend d
                LEFT JOIN pg_proc f ON d.refclassid = 'pg_proc'::regclass AND f.oid = d.refobjid
                LEFT JOIN pg_operator o ON d.refclassid = 'pg_operator'::regclass AND o.oid = d.refobjid
                WHERE ((d.classid = 'pg_attrdef'::regclass AND d.objid IN
                          (SELECT oid FROM pg_attrdef WHERE adrelid = v_relation)) OR
                       (d.classid = 'pg_constraint'::regclass AND d.objid IN
                          (SELECT oid FROM pg_constraint WHERE conrelid = v_relation)) OR
                       (d.classid = 'pg_policy'::regclass AND d.objid IN
                          (SELECT oid FROM pg_policy WHERE polrelid = v_relation)) OR
                       (d.classid = 'pg_class'::regclass AND d.objid IN
                          (SELECT indexrelid FROM pg_index WHERE indrelid = v_relation)))
                  AND (coalesce(f.pronamespace, 'pg_catalog'::regnamespace) <> 'pg_catalog'::regnamespace
                       OR coalesce(o.oprnamespace, 'pg_catalog'::regnamespace) <> 'pg_catalog'::regnamespace
                       OR (d.refclassid='pg_class'::regclass AND d.refobjid<>v_relation)
                       OR (d.refclassid='pg_collation'::regclass AND d.refobjid<>100))
            ) THEN
                RAISE EXCEPTION 'DND schema export refuses foreign expression dependencies';
            END IF;
            SELECT string_agg(format('%I %s%s%s', a.attname,
                       format_type(a.atttypid, a.atttypmod),
                       CASE WHEN a.attnotnull THEN ' NOT NULL' ELSE '' END,
                       CASE WHEN ad.oid IS NULL THEN '' ELSE ' DEFAULT ' || pg_get_expr(ad.adbin, ad.adrelid) END),
                       ', ' ORDER BY a.attnum)
              INTO v_columns FROM pg_attribute a
              LEFT JOIN pg_attrdef ad ON ad.adrelid = a.attrelid AND ad.adnum = a.attnum
             WHERE a.attrelid = v_relation AND a.attnum > 0 AND NOT a.attisdropped;
            RETURN NEXT format('CREATE TABLE public.%I (%s);', v_name, v_columns);
            FOR v_item IN SELECT conname, pg_get_constraintdef(oid) AS definition
                            FROM pg_constraint WHERE conrelid = v_relation ORDER BY conname LOOP
                RETURN NEXT format('ALTER TABLE public.%I ADD CONSTRAINT %I %s;',
                                   v_name, v_item.conname, v_item.definition);
            END LOOP;
            FOR v_item IN SELECT pg_get_indexdef(i.indexrelid) AS definition FROM pg_index i
                          WHERE i.indrelid = v_relation AND NOT EXISTS
                            (SELECT 1 FROM pg_constraint c WHERE c.conindid = i.indexrelid)
                          ORDER BY i.indexrelid LOOP
                RETURN NEXT v_item.definition || ';';
            END LOOP;
            RETURN NEXT format('ALTER TABLE public.%I OWNER TO dnd_generation_owner;', v_name);
            -- CREATE may inherit target default ACLs. Remove them before
            -- replaying the exact source grants, never merge unknown access.
            RETURN NEXT format($ddl$
DO $dnd_acl$
DECLARE a record;
BEGIN
  FOR a IN SELECT DISTINCT x.grantee FROM pg_class c,
           LATERAL aclexplode(coalesce(c.relacl,acldefault('r',c.relowner))) x
           WHERE c.oid=%L::regclass AND x.grantee<>c.relowner LOOP
    EXECUTE format('REVOKE ALL ON TABLE %%s FROM %%s', %L::regclass,
                   CASE WHEN a.grantee=0 THEN 'PUBLIC' ELSE quote_ident(pg_get_userbyid(a.grantee)) END);
  END LOOP;
END
$dnd_acl$;
$ddl$, 'public.' || v_name, 'public.' || v_name);

            FOR v_item IN SELECT a.* FROM pg_class c,
                          LATERAL aclexplode(coalesce(c.relacl, acldefault('r', c.relowner))) a
                          WHERE c.oid = v_relation AND a.grantee <> v_owner LOOP
                IF v_item.grantee = 0 OR v_item.is_grantable THEN
                    RAISE EXCEPTION 'DND schema export refuses public or delegable table grants';
                END IF;
                RETURN NEXT format('GRANT %s ON TABLE public.%I TO %I;',
                    v_item.privilege_type, v_name, pg_get_userbyid(v_item.grantee));
            END LOOP;
            FOR v_item IN SELECT * FROM pg_policy WHERE polrelid = v_relation ORDER BY polname LOOP
                SELECT string_agg(CASE WHEN role_oid = 0 THEN 'PUBLIC'
                                      ELSE quote_ident(pg_get_userbyid(role_oid)) END, ', ' ORDER BY role_oid)
                  INTO v_roles FROM unnest(v_item.polroles) AS role_oid;
                RETURN NEXT format('CREATE POLICY %I ON public.%I AS %s FOR %s TO %s%s%s;',
                    v_item.polname, v_name, CASE WHEN v_item.polpermissive THEN 'PERMISSIVE' ELSE 'RESTRICTIVE' END,
                    CASE v_item.polcmd WHEN 'r' THEN 'SELECT' WHEN 'a' THEN 'INSERT'
                         WHEN 'w' THEN 'UPDATE' WHEN 'd' THEN 'DELETE' ELSE 'ALL' END, v_roles,
                    CASE WHEN v_item.polqual IS NULL THEN '' ELSE
                        ' USING (' || pg_get_expr(v_item.polqual, v_relation) || ')' END,
                    CASE WHEN v_item.polwithcheck IS NULL THEN '' ELSE
                        ' WITH CHECK (' || pg_get_expr(v_item.polwithcheck, v_relation) || ')' END);
            END LOOP;
            FOR v_item IN SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE oid = v_relation LOOP
                IF v_item.relrowsecurity THEN
                    RETURN NEXT format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY;', v_name);
                END IF;
                IF v_item.relforcerowsecurity THEN
                    RETURN NEXT format('ALTER TABLE public.%I FORCE ROW LEVEL SECURITY;', v_name);
                END IF;
            END LOOP;
        END LOOP;
    END;
    $dnd_schema$;

    CREATE OR REPLACE FUNCTION dnd_generation_backup.restore_v1(p_rows JSONB)
    RETURNS void
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
    SET row_security = on
    AS $dnd_restore$
    DECLARE
        v_item JSONB;
        v_relation REGCLASS;
        v_columns TEXT[];
        v_expected_receipts BIGINT;
        v_expected_context BIGINT;
        v_guard JSONB;
        v_guard_count BIGINT;
        v_current_generation BIGINT;
    BEGIN
        IF p_rows IS NULL OR jsonb_typeof(p_rows) <> 'array' THEN
            RAISE EXCEPTION 'DND restore requires a JSON array of staged rows';
        END IF;
        FOR v_item IN SELECT value FROM jsonb_array_elements(p_rows) LOOP
            IF jsonb_typeof(v_item) IS DISTINCT FROM 'object' THEN
                RAISE EXCEPTION 'DND restore refused malformed or foreign staged rows';
            END IF;
            IF NOT COALESCE(v_item ?& ARRAY['ordinal','relation','row'], false)
               OR (v_item - ARRAY['ordinal','relation','row']) <> '{}'::jsonb
               OR jsonb_typeof(v_item->'relation') IS DISTINCT FROM 'string'
               OR jsonb_typeof(v_item->'ordinal') IS DISTINCT FROM 'number'
               OR jsonb_typeof(v_item->'row') IS DISTINCT FROM 'object'
               OR NOT COALESCE(v_item->>'relation' IN
                   ('dnd_generation_mutations','dnd_generation_guard','user_context'), false)
            THEN
                RAISE EXCEPTION 'DND restore refused malformed or foreign staged rows';
            END IF;
            IF v_item->>'ordinal' IS DISTINCT FROM (CASE v_item->>'relation'
                  WHEN 'dnd_generation_mutations' THEN '1'
                  WHEN 'dnd_generation_guard' THEN '2'
                  WHEN 'user_context' THEN '3' END)
            THEN
                RAISE EXCEPTION 'DND restore refused malformed or foreign staged rows';
            END IF;
            v_relation := CASE v_item->>'relation'
                WHEN 'dnd_generation_mutations' THEN 'public.dnd_generation_mutations'::regclass
                WHEN 'dnd_generation_guard' THEN 'public.dnd_generation_guard'::regclass
                WHEN 'user_context' THEN 'public.user_context'::regclass END;
            SELECT array_agg(attname::text) INTO v_columns
            FROM pg_attribute WHERE attrelid = v_relation AND attnum > 0 AND NOT attisdropped;
            IF NOT COALESCE((v_item->'row') ?& v_columns, false)
               OR ((v_item->'row') - v_columns) <> '{}'::jsonb
               OR (v_item->>'relation' = 'user_context'
                   AND v_item->'row'->>'signal_type' IS DISTINCT FROM 'dnd')
               OR (v_item->>'relation' = 'dnd_generation_guard' AND (
                   v_item->'row'->'guard_id' IS DISTINCT FROM '1'::jsonb
                   OR jsonb_typeof(v_item->'row'->'generation') IS DISTINCT FROM 'number'
                   OR NOT COALESCE(v_item->'row'->>'generation' ~ '^(0|[1-9][0-9]*)$', false)
                   OR jsonb_typeof(v_item->'row'->'updated_at') IS DISTINCT FROM 'string'
               ))
            THEN
                RAISE EXCEPTION 'DND restore refused malformed or foreign staged rows';
            END IF;
        END LOOP;

        LOCK TABLE public.dnd_generation_guard, public.dnd_generation_mutations,
                   public.user_context IN SHARE ROW EXCLUSIVE MODE;

        SELECT count(*) INTO v_guard_count
          FROM jsonb_array_elements(p_rows) AS item
         WHERE item->>'relation' = 'dnd_generation_guard';
        IF v_guard_count <> 1 THEN
            RAISE EXCEPTION 'DND restore refused malformed or foreign staged rows: exactly one guard required';
        END IF;
        SELECT item->'row' INTO v_guard
          FROM jsonb_array_elements(p_rows) AS item
         WHERE item->>'relation' = 'dnd_generation_guard';

        SELECT generation INTO v_current_generation
          FROM public.dnd_generation_guard WHERE guard_id = 1;
        -- Only a fresh target: no receipts, no DND context, and a guard that is
        -- still at its seed or already equals the staged snapshot.
        IF EXISTS (SELECT 1 FROM public.dnd_generation_mutations)
           OR EXISTS (SELECT 1 FROM public.user_context WHERE signal_type = 'dnd')
           OR v_current_generation IS NULL
           OR (v_current_generation <> 0
               AND (v_guard IS NULL OR v_current_generation <> (v_guard->>'generation')::bigint))
        THEN
            RAISE EXCEPTION 'DND restore refused: target already holds DND history';
        END IF;

        SELECT count(*) INTO v_expected_receipts FROM jsonb_array_elements(p_rows) AS item
         WHERE item->>'relation' = 'dnd_generation_mutations';
        SELECT count(*) INTO v_expected_context FROM jsonb_array_elements(p_rows) AS item
         WHERE item->>'relation' = 'user_context';

        INSERT INTO public.dnd_generation_mutations
        SELECT (jsonb_populate_record(NULL::public.dnd_generation_mutations, item->'row')).*
          FROM jsonb_array_elements(p_rows) AS item
         WHERE item->>'relation' = 'dnd_generation_mutations'
         ORDER BY (item->'row'->>'generation')::bigint;

        IF v_guard IS NOT NULL THEN
            UPDATE public.dnd_generation_guard AS guard
               SET generation = (v_guard->>'generation')::bigint,
                   updated_at = (v_guard->>'updated_at')::timestamptz
             WHERE guard.guard_id = 1;
        END IF;
        IF EXISTS (
            SELECT 1 FROM public.dnd_generation_mutations AS receipt
             WHERE receipt.generation > (SELECT generation FROM public.dnd_generation_guard)
        ) THEN
            RAISE EXCEPTION 'DND restore refused: receipts exceed the staged guard generation';
        END IF;

        INSERT INTO public.user_context
        SELECT (jsonb_populate_record(NULL::public.user_context, item->'row')).*
          FROM jsonb_array_elements(p_rows) AS item
         WHERE item->>'relation' = 'user_context'
         ORDER BY item->'row'->>'id';

        IF (SELECT count(*) FROM public.dnd_generation_mutations) <> v_expected_receipts
           OR (SELECT count(*) FROM public.user_context WHERE signal_type = 'dnd')
              <> v_expected_context THEN
            RAISE EXCEPTION 'DND restore row-count parity failed';
        END IF;
    END;
    $dnd_restore$;

    EXECUTE 'ALTER FUNCTION dnd_generation_backup.export_v1() OWNER TO dnd_generation_owner';
    EXECUTE 'ALTER FUNCTION dnd_generation_backup.export_schema_v1() OWNER TO dnd_generation_owner';
    EXECUTE 'ALTER FUNCTION dnd_generation_backup.restore_v1(jsonb) OWNER TO dnd_generation_owner';
    REVOKE ALL PRIVILEGES ON SCHEMA dnd_generation_backup FROM PUBLIC;
    REVOKE ALL PRIVILEGES ON FUNCTION dnd_generation_backup.export_v1() FROM PUBLIC;
    REVOKE ALL PRIVILEGES ON FUNCTION dnd_generation_backup.export_schema_v1() FROM PUBLIC;
    REVOKE ALL PRIVILEGES ON FUNCTION dnd_generation_backup.restore_v1(jsonb) FROM PUBLIC;
    GRANT USAGE ON SCHEMA dnd_generation_backup
        TO butlers_backup_export, butlers_backup_restore;
    GRANT EXECUTE ON FUNCTION dnd_generation_backup.export_v1() TO butlers_backup_export;
    GRANT EXECUTE ON FUNCTION dnd_generation_backup.export_schema_v1() TO butlers_backup_export;
    GRANT EXECUTE ON FUNCTION dnd_generation_backup.restore_v1(jsonb) TO butlers_backup_restore;
END;
$dnd_backup_installer$;

REVOKE ALL PRIVILEGES ON FUNCTION dnd_generation_admin.install_backup_interface() FROM PUBLIC;

CREATE OR REPLACE FUNCTION dnd_generation_admin.finalize_interface()
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $dnd_finalizer$
DECLARE
    v_migration_role NAME;
    v_bootstrap_owner OID;
    v_bootstrap_owner_is_superuser BOOLEAN;
    v_admin_schema_owner OID;
    v_admin_configuration_owner OID;
    v_dnd_owner OID;
    v_general_runtime_role OID;
    v_switchboard_runtime_role OID;
    v_user_context_owner OID;
    v_guard_owner OID;
    v_audit_owner OID;
    v_private_schema_owner OID;
    v_gateway_owner OID;
    v_canonical_json_owner OID;
    v_private_mutation_owner OID;
    v_runtime_role NAME;
    v_is_bootstrap_staged BOOLEAN := false;
    v_is_finalized BOOLEAN := false;
BEGIN
    SELECT migration_role INTO v_migration_role
    FROM dnd_generation_admin.bootstrap_configuration
    WHERE singleton;
    SELECT interface_function.proowner INTO v_bootstrap_owner
    FROM pg_proc AS interface_function
    WHERE interface_function.oid = 'dnd_generation_admin.finalize_interface()'::regprocedure;
    SELECT admin_schema.nspowner, bootstrap_owner.rolsuper
    INTO v_admin_schema_owner, v_bootstrap_owner_is_superuser
    FROM pg_namespace AS admin_schema
    JOIN pg_roles AS bootstrap_owner ON bootstrap_owner.oid = admin_schema.nspowner
    WHERE admin_schema.nspname = 'dnd_generation_admin';
    SELECT configuration.relowner INTO v_admin_configuration_owner
    FROM pg_class AS configuration
    JOIN pg_namespace AS admin_schema ON admin_schema.oid = configuration.relnamespace
    WHERE admin_schema.nspname = 'dnd_generation_admin'
      AND configuration.relname = 'bootstrap_configuration'
      AND configuration.relkind = 'r';
    SELECT oid INTO v_dnd_owner
    FROM pg_roles
    WHERE rolname = 'dnd_generation_owner';
    SELECT oid INTO v_general_runtime_role
    FROM pg_roles
    WHERE rolname = 'butler_general_rw';
    SELECT oid INTO v_switchboard_runtime_role
    FROM pg_roles
    WHERE rolname = 'butler_switchboard_rw';

    IF v_migration_role IS NULL OR v_bootstrap_owner IS NULL OR v_dnd_owner IS NULL
       OR v_general_runtime_role IS NULL OR v_switchboard_runtime_role IS NULL
       OR v_admin_schema_owner IS DISTINCT FROM v_bootstrap_owner
       OR v_admin_configuration_owner IS DISTINCT FROM v_bootstrap_owner
       OR NOT COALESCE(v_bootstrap_owner_is_superuser, false)
       OR to_regclass('public.user_context') IS NULL
       OR to_regclass('public.dnd_generation_guard') IS NULL
       OR to_regclass('public.dnd_generation_mutations') IS NULL
       OR to_regnamespace('dnd_generation_private') IS NULL
       OR to_regprocedure(
            'public.context_dnd_mutate(uuid,text,text,timestamptz,text,real,jsonb)'
       ) IS NULL
       OR to_regprocedure(
            'dnd_generation_private.mutate(uuid,text,text,timestamptz,text,real,jsonb)'
       ) IS NULL
       OR to_regprocedure(
            'dnd_generation_private.canonical_json(jsonb)'
       ) IS NULL THEN
        RAISE EXCEPTION
            'DND authority objects must be created by the fixed bootstrap installer';
    END IF;

    -- A direct bootstrap-finalizer retry must observe one stable shared-table
    -- catalog while it validates policy/ownership and repairs final ACLs.
    LOCK TABLE public.user_context IN ACCESS EXCLUSIVE MODE;

    IF NOT EXISTS (
        SELECT 1
        FROM pg_roles
        WHERE oid = v_dnd_owner
          AND NOT rolcanlogin
          AND NOT rolinherit
          AND NOT rolsuper
          AND NOT rolcreaterole
          AND NOT rolcreatedb
          AND NOT rolreplication
          AND NOT rolbypassrls
    ) OR EXISTS (
        SELECT 1
        FROM pg_auth_members
        WHERE roleid = v_dnd_owner OR member = v_dnd_owner
    ) THEN
        RAISE EXCEPTION 'DND generation owner role is untrusted or has memberships';
    END IF;

    SELECT relation.relowner INTO v_user_context_owner
    FROM pg_class AS relation
    WHERE relation.oid = 'public.user_context'::regclass;
    SELECT relation.relowner INTO v_guard_owner
    FROM pg_class AS relation
    WHERE relation.oid = 'public.dnd_generation_guard'::regclass;
    SELECT relation.relowner INTO v_audit_owner
    FROM pg_class AS relation
    WHERE relation.oid = 'public.dnd_generation_mutations'::regclass;
    SELECT nspowner INTO v_private_schema_owner
    FROM pg_namespace WHERE nspname = 'dnd_generation_private';
    SELECT proowner INTO v_gateway_owner
    FROM pg_proc
    WHERE oid = 'public.context_dnd_mutate(uuid,text,text,timestamptz,text,real,jsonb)'::regprocedure;
    SELECT proowner INTO v_canonical_json_owner
    FROM pg_proc
    WHERE oid = 'dnd_generation_private.canonical_json(jsonb)'::regprocedure;
    SELECT proowner INTO v_private_mutation_owner
    FROM pg_proc
    WHERE oid = 'dnd_generation_private.mutate(uuid,text,text,timestamptz,text,real,jsonb)'::regprocedure;

    v_is_bootstrap_staged := COALESCE(
        v_user_context_owner = v_bootstrap_owner
        AND v_guard_owner = v_bootstrap_owner
        AND v_audit_owner = v_bootstrap_owner
        AND v_private_schema_owner = v_bootstrap_owner
        AND v_gateway_owner = v_bootstrap_owner
        AND v_canonical_json_owner = v_bootstrap_owner
        AND v_private_mutation_owner = v_bootstrap_owner,
        false
    );
    v_is_finalized := COALESCE(
        v_user_context_owner = v_dnd_owner
        AND v_guard_owner = v_dnd_owner
        AND v_audit_owner = v_dnd_owner
        AND v_private_schema_owner = v_dnd_owner
        AND v_gateway_owner = v_dnd_owner
        AND v_canonical_json_owner = v_dnd_owner
        AND v_private_mutation_owner = v_dnd_owner,
        false
    );
    IF NOT v_is_bootstrap_staged AND NOT v_is_finalized THEN
        RAISE EXCEPTION 'DND generation interface ownership is untrusted';
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM pg_class AS relation
        WHERE relation.oid = 'public.user_context'::regclass
          AND relation.relrowsecurity
          AND relation.relforcerowsecurity
    )
       OR NOT EXISTS (
            SELECT 1 FROM pg_policy
            WHERE polrelid = 'public.user_context'::regclass
              AND polname = 'dnd_user_context_select' AND polcmd = 'r'
              AND polpermissive
              AND polroles = ARRAY[0]::oid[]
              AND pg_get_expr(polqual, polrelid) = 'true'
       )
       OR NOT EXISTS (
            SELECT 1 FROM pg_policy
            WHERE polrelid = 'public.user_context'::regclass
              AND polname = 'dnd_user_context_insert' AND polcmd = 'a'
              AND polpermissive
              AND polroles = ARRAY[0]::oid[]
              AND lower(COALESCE(pg_get_expr(polwithcheck, polrelid), ''))
                    LIKE '%signal_type%'
              AND lower(COALESCE(pg_get_expr(polwithcheck, polrelid), ''))
                    LIKE '%dnd_generation_owner%'
       )
       OR NOT EXISTS (
            SELECT 1 FROM pg_policy
            WHERE polrelid = 'public.user_context'::regclass
              AND polname = 'dnd_user_context_update' AND polcmd = 'w'
              AND polpermissive
              AND polroles = ARRAY[0]::oid[]
              AND lower(COALESCE(pg_get_expr(polqual, polrelid), ''))
                    LIKE '%signal_type%'
              AND lower(COALESCE(pg_get_expr(polwithcheck, polrelid), ''))
                    LIKE '%dnd_generation_owner%'
       )
       OR NOT EXISTS (
            SELECT 1 FROM pg_policy
            WHERE polrelid = 'public.user_context'::regclass
              AND polname = 'dnd_user_context_delete' AND polcmd = 'd'
              AND polpermissive
              AND polroles = ARRAY[0]::oid[]
              AND lower(COALESCE(pg_get_expr(polqual, polrelid), ''))
                    LIKE '%dnd_generation_owner%'
       )
       OR EXISTS (
            SELECT 1 FROM pg_policy
            WHERE polrelid = 'public.user_context'::regclass
              AND polname NOT IN (
                  'dnd_user_context_select',
                  'dnd_user_context_insert',
                  'dnd_user_context_update',
                  'dnd_user_context_delete'
              )
       ) THEN
        RAISE EXCEPTION 'DND user_context RLS catalog proof is incomplete';
    END IF;

    -- Pin function lookup before handing ownership to the NOLOGIN role.  The
    -- invoker gateway proves current_user; the private definer must re-check
    -- the active SET ROLE because current_user becomes its owner there.
    IF EXISTS (
        SELECT 1
        FROM pg_proc
        WHERE oid = 'public.context_dnd_mutate(uuid,text,text,timestamptz,text,real,jsonb)'::regprocedure
          AND prosecdef
    ) OR EXISTS (
        SELECT 1
        FROM pg_proc
        WHERE oid = 'dnd_generation_private.mutate(uuid,text,text,timestamptz,text,real,jsonb)'::regprocedure
          AND NOT prosecdef
    ) OR EXISTS (
        SELECT 1
        FROM pg_proc
        WHERE oid = 'dnd_generation_private.canonical_json(jsonb)'::regprocedure
          AND prosecdef
    ) THEN
        RAISE EXCEPTION 'DND authority function security attributes are untrusted';
    END IF;
    EXECUTE 'ALTER FUNCTION public.context_dnd_mutate(uuid, text, text, timestamptz, text, real, jsonb) '
        || 'SET search_path = pg_catalog, public, dnd_generation_private, pg_temp';
    EXECUTE 'ALTER FUNCTION dnd_generation_private.canonical_json(jsonb) '
        || 'SET search_path = pg_catalog, pg_temp';
    -- Adopt the current private body first: an installed database may still
    -- carry the pgcrypto digest() body, which cannot resolve once public is
    -- off the definer's search_path.
    PERFORM dnd_generation_admin.install_private_mutation();
    EXECUTE 'ALTER FUNCTION dnd_generation_private.mutate(uuid, text, text, timestamptz, text, real, jsonb) '
        || 'SET search_path = pg_catalog, pg_temp';

    IF v_is_bootstrap_staged THEN
        EXECUTE 'ALTER TABLE public.user_context OWNER TO dnd_generation_owner';
        EXECUTE 'ALTER TABLE public.dnd_generation_guard OWNER TO dnd_generation_owner';
        EXECUTE 'ALTER TABLE public.dnd_generation_mutations OWNER TO dnd_generation_owner';
        EXECUTE 'ALTER SCHEMA dnd_generation_private OWNER TO dnd_generation_owner';
        EXECUTE 'ALTER FUNCTION public.context_dnd_mutate(uuid, text, text, timestamptz, text, real, jsonb) OWNER TO dnd_generation_owner';
        EXECUTE 'ALTER FUNCTION dnd_generation_private.canonical_json(jsonb) OWNER TO dnd_generation_owner';
        EXECUTE 'ALTER FUNCTION dnd_generation_private.mutate(uuid, text, text, timestamptz, text, real, jsonb) OWNER TO dnd_generation_owner';
    END IF;

    EXECUTE 'REVOKE CREATE ON SCHEMA public FROM dnd_generation_owner';
    EXECUTE 'GRANT USAGE ON SCHEMA public TO dnd_generation_owner';
    EXECUTE 'REVOKE ALL PRIVILEGES ON SCHEMA dnd_generation_private FROM PUBLIC';
    EXECUTE 'REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA dnd_generation_private FROM PUBLIC';
    EXECUTE 'REVOKE ALL PRIVILEGES ON ALL FUNCTIONS IN SCHEMA dnd_generation_private FROM PUBLIC';
    EXECUTE 'REVOKE ALL PRIVILEGES ON SCHEMA dnd_generation_admin FROM PUBLIC';
    EXECUTE 'REVOKE ALL PRIVILEGES ON TABLE dnd_generation_admin.bootstrap_configuration FROM PUBLIC';
    EXECUTE 'REVOKE ALL PRIVILEGES ON TABLE public.dnd_generation_guard FROM PUBLIC';
    EXECUTE 'REVOKE ALL PRIVILEGES ON TABLE public.dnd_generation_mutations FROM PUBLIC';
    EXECUTE 'REVOKE ALL PRIVILEGES ON FUNCTION public.context_dnd_mutate(uuid, text, text, timestamptz, text, real, jsonb) FROM PUBLIC';
    EXECUTE 'REVOKE ALL PRIVILEGES ON FUNCTION dnd_generation_private.canonical_json(jsonb) FROM PUBLIC';
    EXECUTE 'REVOKE ALL PRIVILEGES ON FUNCTION dnd_generation_private.mutate(uuid, text, text, timestamptz, text, real, jsonb) FROM PUBLIC';
    EXECUTE 'REVOKE ALL PRIVILEGES ON FUNCTION dnd_generation_admin.finalize_interface() FROM PUBLIC';
    EXECUTE 'REVOKE ALL PRIVILEGES ON FUNCTION dnd_generation_admin.install_interface() FROM PUBLIC';
    EXECUTE 'REVOKE ALL PRIVILEGES ON FUNCTION dnd_generation_admin.install_private_mutation() FROM PUBLIC';
    EXECUTE 'REVOKE ALL PRIVILEGES ON FUNCTION dnd_generation_admin.rollback_interface() FROM PUBLIC';
    EXECUTE 'REVOKE ALL PRIVILEGES ON TABLE public.user_context FROM PUBLIC';

    -- Keep the existing development/non-DND fallback usable by the shared
    -- login. FORCE RLS still rejects every direct DND or DND-crossing write.
    EXECUTE format(
        'GRANT SELECT, INSERT, UPDATE ON TABLE public.user_context TO %I',
        v_migration_role
    );
    EXECUTE format('REVOKE DELETE ON TABLE public.user_context FROM %I', v_migration_role);
    EXECUTE format(
        'REVOKE TRUNCATE, REFERENCES, TRIGGER ON TABLE public.user_context FROM %I',
        v_migration_role
    );

    -- The shared login may retain ordinary non-DND table access through its
    -- runtime role.  It retains no DND authority objects; forced RLS denies
    -- direct DND/crossing DML even when that legacy non-DND grant exists.
    EXECUTE format('REVOKE ALL PRIVILEGES ON SCHEMA dnd_generation_admin FROM %I', v_migration_role);
    EXECUTE format('REVOKE ALL PRIVILEGES ON SCHEMA dnd_generation_private FROM %I', v_migration_role);
    EXECUTE format(
        'REVOKE ALL PRIVILEGES ON TABLE dnd_generation_admin.bootstrap_configuration FROM %I',
        v_migration_role
    );
    EXECUTE format('REVOKE ALL PRIVILEGES ON TABLE public.dnd_generation_guard FROM %I', v_migration_role);
    EXECUTE format('REVOKE ALL PRIVILEGES ON TABLE public.dnd_generation_mutations FROM %I', v_migration_role);
    EXECUTE format(
        'REVOKE ALL PRIVILEGES ON FUNCTION public.context_dnd_mutate(uuid, text, text, timestamptz, text, real, jsonb) FROM %I',
        v_migration_role
    );
    EXECUTE format(
        'REVOKE ALL PRIVILEGES ON FUNCTION dnd_generation_private.canonical_json(jsonb) FROM %I',
        v_migration_role
    );
    EXECUTE format(
        'REVOKE ALL PRIVILEGES ON FUNCTION dnd_generation_private.mutate(uuid, text, text, timestamptz, text, real, jsonb) FROM %I',
        v_migration_role
    );
    EXECUTE format(
        'REVOKE ALL PRIVILEGES ON FUNCTION dnd_generation_admin.finalize_interface() FROM %I',
        v_migration_role
    );
    EXECUTE format(
        'REVOKE ALL PRIVILEGES ON FUNCTION dnd_generation_admin.install_interface() FROM %I',
        v_migration_role
    );
    EXECUTE format(
        'REVOKE ALL PRIVILEGES ON FUNCTION dnd_generation_admin.install_private_mutation() FROM %I',
        v_migration_role
    );
    EXECUTE format(
        'REVOKE ALL PRIVILEGES ON FUNCTION dnd_generation_admin.rollback_interface() FROM %I',
        v_migration_role
    );

    FOREACH v_runtime_role IN ARRAY ARRAY[
        'butler_chronicler_rw',
        'butler_concierge_rw',
        'butler_education_rw',
        'butler_finance_rw',
        'butler_general_rw',
        'butler_health_rw',
        'butler_home_rw',
        'butler_lifestyle_rw',
        'butler_messenger_rw',
        'butler_qa_rw',
        'butler_relationship_rw',
        'butler_switchboard_rw',
        'butler_travel_rw',
        'connector_writer'
    ]::name[] LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = v_runtime_role) THEN
            EXECUTE format('REVOKE ALL PRIVILEGES ON SCHEMA dnd_generation_admin FROM %I', v_runtime_role);
            EXECUTE format('REVOKE ALL PRIVILEGES ON SCHEMA dnd_generation_private FROM %I', v_runtime_role);
            EXECUTE format(
                'REVOKE ALL PRIVILEGES ON TABLE dnd_generation_admin.bootstrap_configuration FROM %I',
                v_runtime_role
            );
            EXECUTE format('REVOKE ALL PRIVILEGES ON TABLE public.dnd_generation_guard FROM %I', v_runtime_role);
            EXECUTE format('REVOKE ALL PRIVILEGES ON TABLE public.dnd_generation_mutations FROM %I', v_runtime_role);
            EXECUTE format(
                'REVOKE ALL PRIVILEGES ON FUNCTION public.context_dnd_mutate(uuid, text, text, timestamptz, text, real, jsonb) FROM %I',
                v_runtime_role
            );
            EXECUTE format(
                'REVOKE ALL PRIVILEGES ON FUNCTION dnd_generation_private.canonical_json(jsonb) FROM %I',
                v_runtime_role
            );
            EXECUTE format(
                'REVOKE ALL PRIVILEGES ON FUNCTION dnd_generation_private.mutate(uuid, text, text, timestamptz, text, real, jsonb) FROM %I',
                v_runtime_role
            );
            EXECUTE format(
                'REVOKE ALL PRIVILEGES ON FUNCTION dnd_generation_admin.finalize_interface() FROM %I',
                v_runtime_role
            );
            EXECUTE format(
                'REVOKE ALL PRIVILEGES ON FUNCTION dnd_generation_admin.install_interface() FROM %I',
                v_runtime_role
            );
            EXECUTE format(
                'REVOKE ALL PRIVILEGES ON FUNCTION dnd_generation_admin.install_private_mutation() FROM %I',
                v_runtime_role
            );
            EXECUTE format(
                'REVOKE ALL PRIVILEGES ON FUNCTION dnd_generation_admin.rollback_interface() FROM %I',
                v_runtime_role
            );
            -- Keep the existing public context read/non-DND write matrix.
            EXECUTE format('GRANT SELECT, INSERT, UPDATE ON TABLE public.user_context TO %I', v_runtime_role);
            EXECUTE format('REVOKE DELETE ON TABLE public.user_context FROM %I', v_runtime_role);
            EXECUTE format(
                'REVOKE TRUNCATE, REFERENCES, TRIGGER ON TABLE public.user_context FROM %I',
                v_runtime_role
            );
            EXECUTE format('GRANT SELECT ON TABLE public.dnd_generation_guard TO %I', v_runtime_role);
        END IF;
    END LOOP;

    -- PostgreSQL checks the private function EXECUTE ACL using the invoker's
    -- current role even when it is called from a SECURITY INVOKER gateway. The
    -- private definer therefore independently validates active SET ROLE and
    -- writer identity; no PUBLIC or noncanonical role receives this privilege.
    FOREACH v_runtime_role IN ARRAY ARRAY['butler_general_rw', 'butler_switchboard_rw']::name[] LOOP
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = v_runtime_role) THEN
            RAISE EXCEPTION 'DND canonical runtime role % is missing', v_runtime_role;
        END IF;
        EXECUTE format('GRANT USAGE ON SCHEMA dnd_generation_private TO %I', v_runtime_role);
        EXECUTE format(
            'GRANT EXECUTE ON FUNCTION public.context_dnd_mutate(uuid, text, text, timestamptz, text, real, jsonb) TO %I',
            v_runtime_role
        );
        EXECUTE format(
            'GRANT EXECUTE ON FUNCTION dnd_generation_private.mutate(uuid, text, text, timestamptz, text, real, jsonb) TO %I',
            v_runtime_role
        );
    END LOOP;

    -- The gateway and private definer are deliberately the only narrow
    -- canonical writer interface. Verify their exact ACL shape after each
    -- finalization so an unlisted runtime/group grant cannot survive a rerun.
    IF NOT has_function_privilege(
        v_general_runtime_role,
        'public.context_dnd_mutate(uuid,text,text,timestamptz,text,real,jsonb)'::regprocedure,
        'EXECUTE'
    ) OR NOT has_function_privilege(
        v_switchboard_runtime_role,
        'public.context_dnd_mutate(uuid,text,text,timestamptz,text,real,jsonb)'::regprocedure,
        'EXECUTE'
    ) OR NOT has_function_privilege(
        v_general_runtime_role,
        'dnd_generation_private.mutate(uuid,text,text,timestamptz,text,real,jsonb)'::regprocedure,
        'EXECUTE'
    ) OR NOT has_function_privilege(
        v_switchboard_runtime_role,
        'dnd_generation_private.mutate(uuid,text,text,timestamptz,text,real,jsonb)'::regprocedure,
        'EXECUTE'
    ) OR NOT has_schema_privilege(
        v_general_runtime_role,
        'dnd_generation_private'::regnamespace,
        'USAGE'
    ) OR NOT has_schema_privilege(
        v_switchboard_runtime_role,
        'dnd_generation_private'::regnamespace,
        'USAGE'
    ) OR EXISTS (
        SELECT 1
        FROM pg_class AS context_relation,
             LATERAL aclexplode(
                 COALESCE(context_relation.relacl, acldefault('r', context_relation.relowner))
             ) AS acl
        WHERE context_relation.oid = 'public.user_context'::regclass
          AND acl.privilege_type IN ('DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER')
          AND acl.grantee <> v_dnd_owner
    ) OR EXISTS (
        SELECT 1
        FROM pg_class AS guard_relation,
             LATERAL aclexplode(
                 COALESCE(guard_relation.relacl, acldefault('r', guard_relation.relowner))
             ) AS acl
        WHERE guard_relation.oid = 'public.dnd_generation_guard'::regclass
          AND acl.privilege_type <> 'SELECT'
          AND acl.grantee <> v_dnd_owner
    ) OR EXISTS (
        SELECT 1
        FROM pg_proc AS interface_function,
             LATERAL aclexplode(
                 COALESCE(
                     interface_function.proacl,
                     acldefault('f', interface_function.proowner)
                 )
             ) AS acl
        WHERE interface_function.oid =
                  'dnd_generation_private.canonical_json(jsonb)'::regprocedure
          AND acl.privilege_type = 'EXECUTE'
          AND acl.grantee <> v_dnd_owner
    ) OR EXISTS (
        SELECT 1
        FROM pg_proc AS interface_function,
             LATERAL aclexplode(
                 COALESCE(
                     interface_function.proacl,
                     acldefault('f', interface_function.proowner)
                 )
             ) AS acl
        WHERE interface_function.oid =
                  'public.context_dnd_mutate(uuid,text,text,timestamptz,text,real,jsonb)'::regprocedure
          AND acl.privilege_type = 'EXECUTE'
          AND acl.grantee NOT IN (
              v_dnd_owner, v_general_runtime_role, v_switchboard_runtime_role
          )
    ) OR EXISTS (
        SELECT 1
        FROM pg_proc AS interface_function,
             LATERAL aclexplode(
                 COALESCE(
                     interface_function.proacl,
                     acldefault('f', interface_function.proowner)
                 )
             ) AS acl
        WHERE interface_function.oid =
                  'dnd_generation_private.mutate(uuid,text,text,timestamptz,text,real,jsonb)'::regprocedure
          AND acl.privilege_type = 'EXECUTE'
          AND acl.grantee NOT IN (
              v_dnd_owner, v_general_runtime_role, v_switchboard_runtime_role
          )
    ) OR EXISTS (
        SELECT 1
        FROM pg_namespace AS private_schema,
             LATERAL aclexplode(
                 COALESCE(private_schema.nspacl, acldefault('n', private_schema.nspowner))
             ) AS acl
        WHERE private_schema.nspname = 'dnd_generation_private'
          AND acl.grantee NOT IN (
              v_dnd_owner, v_general_runtime_role, v_switchboard_runtime_role
          )
    ) OR EXISTS (
        SELECT 1
        FROM pg_class AS audit_relation,
             LATERAL aclexplode(
                 COALESCE(audit_relation.relacl, acldefault('r', audit_relation.relowner))
             ) AS acl
        WHERE audit_relation.oid = 'public.dnd_generation_mutations'::regclass
          AND acl.grantee <> v_dnd_owner
    ) OR EXISTS (
        SELECT 1
        FROM pg_namespace AS admin_schema,
             LATERAL aclexplode(
                 COALESCE(admin_schema.nspacl, acldefault('n', admin_schema.nspowner))
             ) AS acl
        WHERE admin_schema.nspname = 'dnd_generation_admin'
          AND acl.grantee <> v_bootstrap_owner
    ) OR EXISTS (
        SELECT 1
        FROM pg_class AS configuration,
             LATERAL aclexplode(
                 COALESCE(configuration.relacl, acldefault('r', configuration.relowner))
             ) AS acl
        WHERE configuration.oid = 'dnd_generation_admin.bootstrap_configuration'::regclass
          AND acl.grantee <> v_bootstrap_owner
    ) OR EXISTS (
        SELECT 1
        FROM pg_proc AS admin_function,
             LATERAL aclexplode(
                 COALESCE(admin_function.proacl, acldefault('f', admin_function.proowner))
             ) AS acl
        WHERE admin_function.oid IN (
            'dnd_generation_admin.install_interface()'::regprocedure,
            'dnd_generation_admin.finalize_interface()'::regprocedure,
            'dnd_generation_admin.install_private_mutation()'::regprocedure,
            'dnd_generation_admin.rollback_interface()'::regprocedure,
            'dnd_generation_admin.install_backup_interface()'::regprocedure
        )
          AND acl.privilege_type = 'EXECUTE'
          AND acl.grantee <> v_bootstrap_owner
    ) THEN
        RAISE EXCEPTION 'DND authority ACL finalization is incomplete';
    END IF;

    -- Private-history backup interface (bu-cew60z). The dump identity stays
    -- unable to read the three DND relations and gains no grant, membership or
    -- EXECUTE here. Two fixed NOLOGIN roles, each holding exactly one fixed
    -- SECURITY DEFINER function owned by dnd_generation_owner, are the only
    -- way to export or restore the complete DND population. Nothing may log in
    -- as either role until the owner performs the documented activation step;
    -- dnd_generation_owner itself keeps its no-membership fence.
    PERFORM dnd_generation_admin.install_backup_interface();

    EXECUTE 'ALTER DEFAULT PRIVILEGES FOR ROLE dnd_generation_owner IN SCHEMA public REVOKE ALL ON TABLES FROM PUBLIC';
    EXECUTE 'ALTER DEFAULT PRIVILEGES FOR ROLE dnd_generation_owner IN SCHEMA public REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC';
    EXECUTE 'ALTER DEFAULT PRIVILEGES FOR ROLE dnd_generation_owner IN SCHEMA dnd_generation_private REVOKE ALL ON TABLES FROM PUBLIC';
    EXECUTE 'ALTER DEFAULT PRIVILEGES FOR ROLE dnd_generation_owner IN SCHEMA dnd_generation_private REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC';
END;
$dnd_finalizer$;

CREATE OR REPLACE FUNCTION dnd_generation_admin.install_interface()
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $dnd_installer$
DECLARE
    v_migration_role NAME;
    v_bootstrap_owner NAME;
BEGIN
    SELECT migration_role, bootstrap_role
    INTO v_migration_role, v_bootstrap_owner
    FROM dnd_generation_admin.bootstrap_configuration
    WHERE singleton;
    IF v_migration_role IS NULL OR v_bootstrap_owner IS NULL THEN
        RAISE EXCEPTION 'DND generation bootstrap configuration is missing';
    END IF;

    -- ``user_context`` is the legacy shared table this installer hardens.  All
    -- new authority objects must be absent; an arbitrary compatible object is
    -- never repaired or accepted as bootstrap provenance.
    IF to_regclass('public.user_context') IS NULL THEN
        RAISE EXCEPTION 'DND generation requires the canonical public.user_context table';
    END IF;
    -- Preserve this lock through the installer/finalizer handoff. Without it,
    -- the former shared table owner could race a policy/trigger/shape change
    -- between the preflight and final ownership transfer.
    LOCK TABLE public.user_context IN ACCESS EXCLUSIVE MODE;
    -- The bounded rollback returns exactly this known ordinary posture. Do not
    -- harden a table whose owner/RLS state would make that reversal ambiguous.
    IF NOT EXISTS (
        SELECT 1
        FROM pg_class AS relation
        JOIN pg_roles AS migration_role ON migration_role.oid = relation.relowner
        WHERE relation.oid = 'public.user_context'::regclass
          AND migration_role.rolname = v_migration_role
    ) OR EXISTS (
        SELECT 1
        FROM pg_class AS relation
        WHERE relation.oid = 'public.user_context'::regclass
          AND (relation.relrowsecurity OR relation.relforcerowsecurity)
    ) THEN
        RAISE EXCEPTION
            'DND generation requires the recorded pre-guard ownership and ordinary RLS posture';
    END IF;
    IF to_regclass('public.dnd_generation_guard') IS NOT NULL
       OR to_regclass('public.dnd_generation_mutations') IS NOT NULL
       OR to_regnamespace('dnd_generation_private') IS NOT NULL
       OR to_regprocedure(
            'public.context_dnd_mutate(uuid,text,text,timestamptz,text,real,jsonb)'
       ) IS NOT NULL
       OR to_regprocedure(
            'dnd_generation_private.mutate(uuid,text,text,timestamptz,text,real,jsonb)'
       ) IS NOT NULL
       -- RLS permissive policies compose with OR. Do not permit an
       -- attacker-created broad policy to survive beside the DND policies we
       -- are about to install: the pre-DND table must have no user policies at
       -- all, not merely no policy with a familiar DND name.
       OR EXISTS (
            SELECT 1 FROM pg_policy
            WHERE polrelid = 'public.user_context'::regclass
       )
       OR EXISTS (
            SELECT 1 FROM pg_trigger
            WHERE tgrelid = 'public.user_context'::regclass
              AND NOT tgisinternal
       ) THEN
        RAISE EXCEPTION
            'DND authority interface must be absent before fixed bootstrap installation';
    END IF;
    -- This is an ownership handoff of a pre-existing shared table. Verify the
    -- entire known core shape rather than adopting a compatible-looking table
    -- with attacker-added columns, altered types, or a missing upsert key.
    IF (SELECT count(*)
        FROM pg_attribute AS attribute
        WHERE attribute.attrelid = 'public.user_context'::regclass
          AND attribute.attnum > 0
          AND NOT attribute.attisdropped) <> 9
       OR NOT EXISTS (
            SELECT 1
            FROM pg_attribute AS attribute
            WHERE attribute.attrelid = 'public.user_context'::regclass
              AND attribute.attname = 'id'
              AND attribute.atttypid = 'uuid'::regtype
              AND attribute.attnotnull
       )
       OR NOT EXISTS (
            SELECT 1
            FROM pg_attribute AS attribute
            WHERE attribute.attrelid = 'public.user_context'::regclass
              AND attribute.attname = 'signal_type'
              AND attribute.atttypid = 'text'::regtype
              AND attribute.attnotnull
       )
       OR NOT EXISTS (
            SELECT 1
            FROM pg_attribute AS attribute
            WHERE attribute.attrelid = 'public.user_context'::regclass
              AND attribute.attname = 'value'
              AND attribute.atttypid = 'text'::regtype
              AND NOT attribute.attnotnull
       )
       OR NOT EXISTS (
            SELECT 1
            FROM pg_attribute AS attribute
            WHERE attribute.attrelid = 'public.user_context'::regclass
              AND attribute.attname = 'set_by_butler'
              AND attribute.atttypid = 'text'::regtype
              AND attribute.attnotnull
       )
       OR NOT EXISTS (
            SELECT 1
            FROM pg_attribute AS attribute
            WHERE attribute.attrelid = 'public.user_context'::regclass
              AND attribute.attname = 'set_at'
              AND attribute.atttypid = 'timestamptz'::regtype
              AND attribute.attnotnull
       )
       OR NOT EXISTS (
            SELECT 1
            FROM pg_attribute AS attribute
            WHERE attribute.attrelid = 'public.user_context'::regclass
              AND attribute.attname = 'expires_at'
              AND attribute.atttypid = 'timestamptz'::regtype
              AND attribute.attnotnull
       )
       OR NOT EXISTS (
            SELECT 1
            FROM pg_attribute AS attribute
            WHERE attribute.attrelid = 'public.user_context'::regclass
              AND attribute.attname = 'confidence'
              AND attribute.atttypid = 'real'::regtype
              AND attribute.attnotnull
       )
       OR NOT EXISTS (
            SELECT 1
            FROM pg_attribute AS attribute
            WHERE attribute.attrelid = 'public.user_context'::regclass
              AND attribute.attname = 'metadata'
              AND attribute.atttypid = 'jsonb'::regtype
              AND NOT attribute.attnotnull
       )
       OR NOT EXISTS (
            SELECT 1
            FROM pg_attribute AS attribute
            WHERE attribute.attrelid = 'public.user_context'::regclass
              AND attribute.attname = 'superseded_at'
              AND attribute.atttypid = 'timestamptz'::regtype
              AND NOT attribute.attnotnull
       )
       OR NOT EXISTS (
            SELECT 1
            FROM pg_constraint AS constraint_row
            WHERE constraint_row.conrelid = 'public.user_context'::regclass
              AND constraint_row.contype = 'p'
              AND constraint_row.conkey = ARRAY[
                  (SELECT attribute.attnum
                   FROM pg_attribute AS attribute
                   WHERE attribute.attrelid = 'public.user_context'::regclass
                     AND attribute.attname = 'id')
              ]::smallint[]
       )
       OR NOT EXISTS (
            SELECT 1
            FROM pg_constraint AS constraint_row
            WHERE constraint_row.conrelid = 'public.user_context'::regclass
              AND constraint_row.contype = 'u'
              AND constraint_row.conkey = ARRAY[
                  (SELECT attribute.attnum
                   FROM pg_attribute AS attribute
                   WHERE attribute.attrelid = 'public.user_context'::regclass
                     AND attribute.attname = 'signal_type'),
                  (SELECT attribute.attnum
                   FROM pg_attribute AS attribute
                   WHERE attribute.attrelid = 'public.user_context'::regclass
                     AND attribute.attname = 'set_by_butler')
              ]::smallint[]
       )
       OR (SELECT count(*)
           FROM pg_constraint AS constraint_row
           WHERE constraint_row.conrelid = 'public.user_context'::regclass) <> 3
       OR NOT EXISTS (
            SELECT 1
            FROM pg_constraint AS constraint_row
            WHERE constraint_row.conrelid = 'public.user_context'::regclass
              AND constraint_row.conname = 'user_context_confidence_check'
              AND constraint_row.contype = 'c'
       )
       OR EXISTS (
            SELECT 1
            FROM pg_depend AS dependency
            JOIN pg_proc AS referenced_function ON referenced_function.oid = dependency.refobjid
            JOIN pg_namespace AS function_schema
                ON function_schema.oid = referenced_function.pronamespace
            JOIN pg_constraint AS constraint_row ON constraint_row.oid = dependency.objid
            WHERE dependency.classid = 'pg_constraint'::regclass
              AND dependency.refclassid = 'pg_proc'::regclass
              AND constraint_row.conrelid = 'public.user_context'::regclass
              AND function_schema.nspname <> 'pg_catalog'
       )
       OR EXISTS (
            SELECT 1
            FROM pg_depend AS dependency
            JOIN pg_operator AS referenced_operator ON referenced_operator.oid = dependency.refobjid
            JOIN pg_namespace AS operator_schema
                ON operator_schema.oid = referenced_operator.oprnamespace
            JOIN pg_constraint AS constraint_row ON constraint_row.oid = dependency.objid
            WHERE dependency.classid = 'pg_constraint'::regclass
              AND dependency.refclassid = 'pg_operator'::regclass
              AND constraint_row.conrelid = 'public.user_context'::regclass
              AND operator_schema.nspname <> 'pg_catalog'
       )
       OR (SELECT count(*)
           FROM pg_index AS index_row
           WHERE index_row.indrelid = 'public.user_context'::regclass) <> 3
       OR EXISTS (
            SELECT 1
            FROM pg_index AS index_row
            WHERE index_row.indrelid = 'public.user_context'::regclass
              AND index_row.indexprs IS NOT NULL
       )
       OR NOT EXISTS (
            SELECT 1
            FROM pg_index AS index_row
            JOIN pg_class AS index_relation ON index_relation.oid = index_row.indexrelid
            WHERE index_row.indrelid = 'public.user_context'::regclass
              AND index_relation.relname = 'idx_user_context_active_signals'
              AND NOT index_row.indisprimary
              AND NOT index_row.indisunique
              -- pg_index.indkey is an int2vector, not a smallint[] like
              -- pg_constraint.conkey. Compare its single key directly while
              -- proving no included or additional index attributes exist.
              AND index_row.indnkeyatts = 1
              AND index_row.indnatts = 1
              AND index_row.indkey[0] = (
                  SELECT attribute.attnum
                  FROM pg_attribute AS attribute
                  WHERE attribute.attrelid = 'public.user_context'::regclass
                    AND attribute.attname = 'signal_type'
              )
              AND pg_get_expr(index_row.indpred, index_row.indrelid)
                    = '(superseded_at IS NULL)'
       )
       OR EXISTS (
            SELECT 1
            FROM pg_rewrite AS rewrite_rule
            WHERE rewrite_rule.ev_class = 'public.user_context'::regclass
              AND rewrite_rule.rulename <> '_RETURN'
       ) THEN
        RAISE EXCEPTION 'DND generation requires the canonical user_context shape';
    END IF;

    EXECUTE format('ALTER TABLE public.user_context OWNER TO %I', v_bootstrap_owner);
    CREATE SCHEMA dnd_generation_private AUTHORIZATION dnd_generation_owner;
    -- Create it under the bootstrap owner first so finalizer provenance is
    -- explicit; the final ownership handoff happens only after full catalog
    -- and ACL proof.
    EXECUTE format('ALTER SCHEMA dnd_generation_private OWNER TO %I', v_bootstrap_owner);

    CREATE TABLE public.dnd_generation_guard (
        guard_id SMALLINT PRIMARY KEY DEFAULT 1 CHECK (guard_id = 1),
        generation BIGINT NOT NULL DEFAULT 0 CHECK (generation >= 0),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
    );
    INSERT INTO public.dnd_generation_guard (guard_id, generation)
    VALUES (1, 0);

    CREATE TABLE public.dnd_generation_mutations (
        mutation_id UUID PRIMARY KEY,
        generation BIGINT NOT NULL CHECK (generation >= 0),
        writer TEXT NOT NULL CHECK (writer IN ('general', 'switchboard')),
        operation TEXT NOT NULL CHECK (operation IN ('set', 'clear')),
        correlation TEXT NOT NULL CHECK (
            correlation ~ '^dnd-action:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
        ),
        requested_expires_at TIMESTAMPTZ,
        effective_expires_at TIMESTAMPTZ,
        semantic_fingerprint_version SMALLINT NOT NULL,
        semantic_fingerprint TEXT NOT NULL,
        committed_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
        CHECK (
            (operation = 'set' AND effective_expires_at IS NOT NULL)
            OR (operation = 'clear' AND requested_expires_at IS NULL AND effective_expires_at IS NULL)
        )
    );
    CREATE UNIQUE INDEX dnd_generation_mutations_generation_key
        ON public.dnd_generation_mutations (generation);

    ALTER TABLE public.user_context ENABLE ROW LEVEL SECURITY;
    ALTER TABLE public.user_context FORCE ROW LEVEL SECURITY;
    CREATE POLICY dnd_user_context_select ON public.user_context
        FOR SELECT TO PUBLIC USING (true);
    CREATE POLICY dnd_user_context_insert ON public.user_context
        FOR INSERT TO PUBLIC
        WITH CHECK (signal_type <> 'dnd' OR current_user = 'dnd_generation_owner');
    CREATE POLICY dnd_user_context_update ON public.user_context
        FOR UPDATE TO PUBLIC
        USING (signal_type <> 'dnd' OR current_user = 'dnd_generation_owner')
        WITH CHECK (signal_type <> 'dnd' OR current_user = 'dnd_generation_owner');
    CREATE POLICY dnd_user_context_delete ON public.user_context
        FOR DELETE TO PUBLIC
        USING (signal_type <> 'dnd' OR current_user = 'dnd_generation_owner');

    CREATE FUNCTION dnd_generation_private.canonical_json(p_document JSONB)
    RETURNS TEXT
    LANGUAGE plpgsql
    IMMUTABLE
    SECURITY INVOKER
    SET search_path = pg_catalog, pg_temp
    AS $dnd_canonical_json$
    DECLARE
        v_kind TEXT;
        v_rendered TEXT;
    BEGIN
        IF p_document IS NULL THEN
            RETURN 'null';
        END IF;

        v_kind := jsonb_typeof(p_document);
        IF v_kind = 'object' THEN
            -- JSONB gives deterministic structural semantics, while this
            -- explicit rendering also normalizes Unicode object keys. A pair
            -- of distinct source keys that normalizes to the same NFC key is
            -- ambiguous for replay identity and must fail closed.
            IF EXISTS (
                SELECT 1
                FROM (
                    SELECT "normalize"(entry.key, 'NFC') AS normalized_key
                    FROM jsonb_each(p_document) AS entry
                ) AS normalized_keys
                GROUP BY normalized_key
                HAVING count(*) > 1
            ) THEN
                RAISE EXCEPTION 'DND metadata has duplicate NFC-normalized keys';
            END IF;

            SELECT '{' || string_agg(
                to_jsonb("normalize"(entry.key, 'NFC'))::text
                || ':' || dnd_generation_private.canonical_json(entry.value),
                ',' ORDER BY convert_to("normalize"(entry.key, 'NFC'), 'UTF8')
            ) || '}'
            INTO v_rendered
            FROM jsonb_each(p_document) AS entry;
            RETURN COALESCE(v_rendered, '{}');
        ELSIF v_kind = 'array' THEN
            SELECT '[' || string_agg(
                dnd_generation_private.canonical_json(entry.value),
                ',' ORDER BY entry.ordinality
            ) || ']'
            INTO v_rendered
            FROM jsonb_array_elements(p_document) WITH ORDINALITY AS entry(value, ordinality);
            RETURN COALESCE(v_rendered, '[]');
        ELSIF v_kind = 'string' THEN
            RETURN to_jsonb("normalize"(p_document #>> '{}', 'NFC'))::text;
        ELSIF v_kind = 'number' THEN
            -- JSONB rejects non-JSON numeric input, but keep the canonical
            -- form explicit: numeric display scale must not make 1, 1.0, and
            -- 1.00 distinct replay identities. PostgreSQL numeric NaN is not
            -- a valid JSON number and is rejected defensively if encountered.
            IF (p_document #>> '{}')::numeric = 'NaN'::numeric THEN
                RAISE EXCEPTION 'DND metadata numeric value is not finite';
            END IF;
            RETURN trim_scale((p_document #>> '{}')::numeric)::text;
        END IF;

        -- JSONB renders scalar booleans and null deterministically.
        RETURN p_document::text;
    END;
    $dnd_canonical_json$;

    -- The private mutation body is defined once, in
    -- dnd_generation_admin.install_private_mutation, which finalize_interface
    -- re-adopts on every init-db rerun.
    PERFORM dnd_generation_admin.install_private_mutation();

    CREATE FUNCTION public.context_dnd_mutate(
        p_mutation_id UUID,
        p_writer TEXT,
        p_operation TEXT,
        p_requested_expires_at TIMESTAMPTZ,
        p_value TEXT,
        p_confidence REAL,
        p_metadata JSONB
    )
    RETURNS TABLE (
        mutation_id UUID,
        generation BIGINT,
        writer TEXT,
        operation TEXT,
        correlation TEXT,
        requested_expires_at TIMESTAMPTZ,
        effective_expires_at TIMESTAMPTZ,
        committed_at TIMESTAMPTZ
    )
    LANGUAGE plpgsql
    SECURITY INVOKER
    SET search_path = pg_catalog, public, dnd_generation_private, pg_temp
    AS $dnd_gateway$
    DECLARE
        v_effective_writer TEXT;
    BEGIN
        IF current_user = 'butler_general_rw' THEN
            v_effective_writer := 'general';
        ELSIF current_user = 'butler_switchboard_rw' THEN
            v_effective_writer := 'switchboard';
        ELSE
            RAISE EXCEPTION 'DND gateway requires an active canonical runtime role';
        END IF;
        IF p_writer IS DISTINCT FROM v_effective_writer THEN
            RAISE EXCEPTION 'DND writer does not match the gateway active role';
        END IF;
        RETURN QUERY
        SELECT * FROM dnd_generation_private.mutate(
            p_mutation_id, p_writer, p_operation,
            p_requested_expires_at, p_value, p_confidence, p_metadata
        );
    END;
    $dnd_gateway$;

    PERFORM dnd_generation_admin.finalize_interface();
END;
$dnd_installer$;

CREATE OR REPLACE FUNCTION dnd_generation_admin.rollback_interface()
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $dnd_rollback$
DECLARE
    v_migration_role NAME;
    v_generation BIGINT;
    v_session_is_superuser BOOLEAN;
BEGIN
    SELECT rolsuper
    INTO v_session_is_superuser
    FROM pg_roles
    WHERE rolname = session_user;
    IF NOT COALESCE(v_session_is_superuser, false) THEN
        RAISE EXCEPTION 'core_197 downgrade requires the managed privileged bootstrap owner';
    END IF;

    IF to_regclass('public.user_context') IS NULL
       OR to_regclass('public.dnd_generation_guard') IS NULL
       OR to_regclass('public.dnd_generation_mutations') IS NULL
       OR to_regnamespace('dnd_generation_private') IS NULL
       OR to_regprocedure(
            'public.context_dnd_mutate(uuid,text,text,timestamptz,text,real,jsonb)'
       ) IS NULL
       OR to_regprocedure(
            'dnd_generation_private.mutate(uuid,text,text,timestamptz,text,real,jsonb)'
       ) IS NULL
       OR to_regprocedure('dnd_generation_private.canonical_json(jsonb)') IS NULL THEN
        RAISE EXCEPTION 'core_197 rollback requires the complete trusted DND interface';
    END IF;

    -- A durable replay receipt or any advanced generation proves that a
    -- consumer may depend on this boundary.  That state needs an explicitly
    -- planned, audited recovery migration rather than destructive reseeding.
    IF EXISTS (SELECT 1 FROM public.dnd_generation_mutations) THEN
        RAISE EXCEPTION
            'core_197 rollback refuses durable DND replay receipts; use a planned audited rollback';
    END IF;
    SELECT generation
    INTO v_generation
    FROM public.dnd_generation_guard
    WHERE guard_id = 1;
    IF NOT FOUND OR v_generation IS NULL OR v_generation <> 0 THEN
        RAISE EXCEPTION
            'core_197 rollback refuses a nonzero DND generation; use a planned audited rollback';
    END IF;

    -- This only accepts the bootstrap-produced shape.  It cannot adopt an
    -- attacker-shaped authority boundary before reopening the ordinary path.
    PERFORM dnd_generation_admin.finalize_interface();
    LOCK TABLE public.user_context IN ACCESS EXCLUSIVE MODE;

    SELECT generation
    INTO v_generation
    FROM public.dnd_generation_guard
    WHERE guard_id = 1
    FOR UPDATE;
    IF NOT FOUND OR v_generation IS NULL OR v_generation <> 0 THEN
        RAISE EXCEPTION
            'core_197 rollback refuses a nonzero DND generation; use a planned audited rollback';
    END IF;
    IF EXISTS (SELECT 1 FROM public.dnd_generation_mutations) THEN
        RAISE EXCEPTION
            'core_197 rollback refuses durable DND replay receipts; use a planned audited rollback';
    END IF;

    SELECT migration_role
    INTO v_migration_role
    FROM dnd_generation_admin.bootstrap_configuration
    WHERE singleton;
    IF v_migration_role IS NULL
       OR NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = v_migration_role) THEN
        RAISE EXCEPTION 'core_197 rollback has no trusted migration-role handoff';
    END IF;

    DROP FUNCTION public.context_dnd_mutate(uuid, text, text, timestamptz, text, real, jsonb);
    DROP FUNCTION dnd_generation_private.mutate(uuid, text, text, timestamptz, text, real, jsonb);
    DROP FUNCTION dnd_generation_private.canonical_json(jsonb);
    DROP SCHEMA IF EXISTS dnd_generation_backup CASCADE;
    DROP SCHEMA dnd_generation_private;
    DROP TABLE public.dnd_generation_mutations;
    DROP TABLE public.dnd_generation_guard;

    ALTER TABLE public.user_context NO FORCE ROW LEVEL SECURITY;
    ALTER TABLE public.user_context DISABLE ROW LEVEL SECURITY;
    DROP POLICY dnd_user_context_delete ON public.user_context;
    DROP POLICY dnd_user_context_update ON public.user_context;
    DROP POLICY dnd_user_context_insert ON public.user_context;
    DROP POLICY dnd_user_context_select ON public.user_context;
    EXECUTE format('ALTER TABLE public.user_context OWNER TO %I', v_migration_role);

    -- Re-upgrade is still possible, but only through the same fixed bootstrap
    -- installer.  The ordinary migration role never receives rollback access.
    EXECUTE format('REVOKE ALL PRIVILEGES ON FUNCTION dnd_generation_admin.rollback_interface() FROM %I', v_migration_role);
    EXECUTE format('GRANT USAGE ON SCHEMA dnd_generation_admin TO %I', v_migration_role);
    EXECUTE format(
        'GRANT EXECUTE ON FUNCTION dnd_generation_admin.install_interface() TO %I',
        v_migration_role
    );
END;
$dnd_rollback$;

REVOKE ALL PRIVILEGES ON FUNCTION dnd_generation_admin.finalize_interface() FROM PUBLIC;
REVOKE ALL PRIVILEGES ON FUNCTION dnd_generation_admin.install_interface() FROM PUBLIC;
REVOKE ALL PRIVILEGES ON FUNCTION dnd_generation_admin.rollback_interface() FROM PUBLIC;

DO $$
DECLARE
    v_migration_role NAME := COALESCE(
        NULLIF(current_setting('butlers.connecting_user', true), ''),
        'butlers'
    )::name;
BEGIN
    -- Keep the migration login unable to call a finalizer or self-install a
    -- named object except through the narrow one-time installer handoff.
    EXECUTE format('REVOKE ALL PRIVILEGES ON SCHEMA dnd_generation_admin FROM %I', v_migration_role);
    EXECUTE format(
        'REVOKE ALL PRIVILEGES ON FUNCTION dnd_generation_admin.finalize_interface() FROM %I',
        v_migration_role
    );
    EXECUTE format(
        'REVOKE ALL PRIVILEGES ON FUNCTION dnd_generation_admin.install_interface() FROM %I',
        v_migration_role
    );
    EXECUTE format(
        'REVOKE ALL PRIVILEGES ON FUNCTION dnd_generation_admin.install_private_mutation() FROM %I',
        v_migration_role
    );
    EXECUTE format(
        'REVOKE ALL PRIVILEGES ON FUNCTION dnd_generation_admin.rollback_interface() FROM %I',
        v_migration_role
    );

    IF to_regclass('public.dnd_generation_guard') IS NOT NULL
       OR to_regclass('public.dnd_generation_mutations') IS NOT NULL
       OR to_regnamespace('dnd_generation_private') IS NOT NULL
       OR to_regprocedure(
            'public.context_dnd_mutate(uuid,text,text,timestamptz,text,real,jsonb)'
       ) IS NOT NULL
       OR to_regprocedure(
            'dnd_generation_private.mutate(uuid,text,text,timestamptz,text,real,jsonb)'
       ) IS NOT NULL THEN
        PERFORM dnd_generation_admin.finalize_interface();
    ELSE
        EXECUTE format('GRANT USAGE ON SCHEMA dnd_generation_admin TO %I', v_migration_role);
        EXECUTE format(
            'GRANT EXECUTE ON FUNCTION dnd_generation_admin.install_interface() TO %I',
            v_migration_role
        );
    END IF;
END;
$$;

-- Operator observation/reissue is installed only through this privileged,
-- versioned upgrader.  The shared migration/dashboard login receives no raw
-- outbox privilege: it can call the fixed content-blind projections and the
-- one state-checked successor operation only.
CREATE OR REPLACE FUNCTION public.runtime_attention_upgrade_operator_v3()
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $runtime_attention_operator_v3$
DECLARE
    v_migration_role NAME;
BEGIN
    SELECT migration_role INTO v_migration_role
    FROM runtime_attention_admin.bootstrap_configuration
    WHERE singleton;
    IF v_migration_role IS NULL
       OR to_regclass('public.runtime_attention_outbox') IS NULL
       OR to_regclass('public.runtime_attention_delivery_lease') IS NULL THEN
        RAISE EXCEPTION 'runtime-attention operator upgrade requires the finalized outbox';
    END IF;
    IF NOT COALESCE((SELECT rolsuper FROM pg_roles WHERE rolname = session_user), false)
       AND session_user <> v_migration_role THEN
        RAISE EXCEPTION 'runtime-attention operator upgrade requires its configured migration role';
    END IF;

    CREATE TABLE IF NOT EXISTS public.runtime_attention_operator_control (
        singleton BOOLEAN PRIMARY KEY DEFAULT true CHECK (singleton),
        interface_version INTEGER NOT NULL CHECK (interface_version = 3),
        reissue_enabled BOOLEAN NOT NULL
    );
    INSERT INTO public.runtime_attention_operator_control (
        singleton, interface_version, reissue_enabled
    ) VALUES (true, 3, true)
    ON CONFLICT (singleton) DO UPDATE SET
        interface_version = 3,
        reissue_enabled = true;

    -- A manual successor is a distinct delivery episode, but its delivery
    -- message still needs the original bounded model-breaker context and
    -- review door.  Keep the immutable allowlist narrow while admitting that
    -- copied context plus the direct-parent lineage marker.
    ALTER TABLE public.runtime_attention_outbox
        DROP CONSTRAINT ck_runtime_attention_outbox_snapshot_allowlist,
        ADD CONSTRAINT ck_runtime_attention_outbox_snapshot_allowlist CHECK (
            (manual_reissue_of IS NULL AND source = 'model_breaker'
                AND source_snapshot ?& ARRAY[
                    'catalog_entry_id', 'alias', 'model_id',
                    'triggering_attempt_id', 'consecutive_failures'
                ]
                AND source_snapshot - ARRAY[
                    'catalog_entry_id', 'alias', 'model_id',
                    'triggering_attempt_id', 'consecutive_failures'
                ] = '{}'::jsonb)
            OR (manual_reissue_of IS NULL AND source = 'fleet_halt'
                AND source_snapshot ?& ARRAY['month', 'denied_count', 'first_denied_at']
                AND source_snapshot - ARRAY['month', 'denied_count', 'first_denied_at']
                    = '{}'::jsonb)
            OR (manual_reissue_of IS NOT NULL AND source = 'model_breaker'
                AND source_snapshot ?& ARRAY[
                    'catalog_entry_id', 'alias', 'model_id', 'triggering_attempt_id',
                    'consecutive_failures', 'reissue_of'
                ]
                AND source_snapshot - ARRAY[
                    'catalog_entry_id', 'alias', 'model_id', 'triggering_attempt_id',
                    'consecutive_failures', 'reissue_of'
                ] = '{}'::jsonb)
        ),
        DROP CONSTRAINT ck_runtime_attention_outbox_payload_allowlist,
        ADD CONSTRAINT ck_runtime_attention_outbox_payload_allowlist CHECK (
            (manual_reissue_of IS NULL AND source = 'model_breaker'
                AND payload ?& ARRAY['classification', 'consecutive_failures', 'door']
                AND payload - ARRAY['classification', 'consecutive_failures', 'door']
                    = '{}'::jsonb)
            OR (manual_reissue_of IS NULL AND source = 'fleet_halt'
                AND payload ?& ARRAY['classification', 'door']
                AND payload - ARRAY['classification', 'door'] = '{}'::jsonb)
            OR (manual_reissue_of IS NOT NULL AND source = 'model_breaker'
                AND payload ?& ARRAY['classification', 'consecutive_failures', 'door']
                AND payload - ARRAY['classification', 'consecutive_failures', 'door']
                    = '{}'::jsonb)
        );

    CREATE OR REPLACE FUNCTION public.observe_runtime_attention_models()
    RETURNS TABLE (
        catalog_entry_id UUID,
        episode_id UUID,
        lifecycle_state TEXT,
        created_at TIMESTAMPTZ,
        updated_at TIMESTAMPTZ,
        delivered_at TIMESTAMPTZ,
        delivery_error_class TEXT,
        delivery_error_detail TEXT,
        manual_reissue_of UUID,
        successor_id UUID
    )
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
    AS $observe_runtime_attention_models$
    BEGIN
        IF COALESCE(current_setting('role', true), 'none') <> 'none' THEN
            RAISE EXCEPTION 'runtime-attention operator observation forbids SET ROLE'
                USING ERRCODE = '42501';
        END IF;
        RETURN QUERY
        SELECT DISTINCT ON (resolved.catalog_entry_id)
            resolved.catalog_entry_id,
            resolved.episode_id,
            resolved.lifecycle_state,
            resolved.created_at,
            resolved.updated_at,
            resolved.delivered_at,
            resolved.delivery_error_class,
            resolved.delivery_error_detail,
            resolved.manual_reissue_of,
            child.id AS successor_id
        FROM (
            SELECT
                COALESCE(
                    NULLIF(episode.source_snapshot->>'catalog_entry_id', '')::uuid,
                    NULLIF(parent.source_snapshot->>'catalog_entry_id', '')::uuid
                ) AS catalog_entry_id,
                episode.id AS episode_id,
                episode.lifecycle_state,
                episode.created_at,
                episode.updated_at,
                episode.delivered_at,
                episode.delivery_error_class,
                episode.delivery_error_detail,
                episode.manual_reissue_of
            FROM public.runtime_attention_outbox AS episode
            LEFT JOIN public.runtime_attention_outbox AS parent
              ON parent.id = episode.manual_reissue_of
            WHERE episode.source = 'model_breaker'
        ) AS resolved
        LEFT JOIN public.runtime_attention_outbox AS child
          ON child.manual_reissue_of = resolved.episode_id
        WHERE resolved.catalog_entry_id IS NOT NULL
        ORDER BY resolved.catalog_entry_id, resolved.created_at DESC, resolved.episode_id DESC;
    END;
    $observe_runtime_attention_models$;

    CREATE OR REPLACE FUNCTION public.observe_runtime_attention_fleet_halt()
    RETURNS TABLE (
        episode_id UUID,
        lifecycle_state TEXT,
        created_at TIMESTAMPTZ,
        updated_at TIMESTAMPTZ,
        delivered_at TIMESTAMPTZ,
        delivery_error_class TEXT,
        delivery_error_detail TEXT
    )
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
    AS $observe_runtime_attention_fleet_halt$
    BEGIN
        IF COALESCE(current_setting('role', true), 'none') <> 'none' THEN
            RAISE EXCEPTION 'runtime-attention operator observation forbids SET ROLE'
                USING ERRCODE = '42501';
        END IF;
        RETURN QUERY
        SELECT episode.id, episode.lifecycle_state, episode.created_at,
               episode.updated_at, episode.delivered_at,
               episode.delivery_error_class, episode.delivery_error_detail
        FROM public.runtime_attention_outbox AS episode
        WHERE episode.source = 'fleet_halt'
          AND episode.fleet_halt_month = date_trunc('month', now() AT TIME ZONE 'UTC')::date
        ORDER BY episode.created_at DESC, episode.id DESC
        LIMIT 1;
    END;
    $observe_runtime_attention_fleet_halt$;

    CREATE OR REPLACE FUNCTION public.reissue_runtime_attention_episode(p_original_id UUID)
    RETURNS TABLE (
        original_episode_id UUID,
        successor_episode_id UUID,
        successor_state TEXT,
        created BOOLEAN
    )
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
    AS $reissue_runtime_attention_episode$
    DECLARE
        v_original public.runtime_attention_outbox%ROWTYPE;
        v_successor public.runtime_attention_outbox%ROWTYPE;
        v_created BOOLEAN := false;
        v_enabled BOOLEAN;
    BEGIN
        IF COALESCE(current_setting('role', true), 'none') <> 'none' THEN
            RAISE EXCEPTION 'runtime-attention operator reissue forbids SET ROLE'
                USING ERRCODE = '42501';
        END IF;
        SELECT reissue_enabled INTO v_enabled
        FROM public.runtime_attention_operator_control WHERE singleton;
        IF NOT COALESCE(v_enabled, false) THEN
            RAISE EXCEPTION 'runtime-attention manual reissue is disabled'
                USING ERRCODE = '55000';
        END IF;

        PERFORM pg_advisory_xact_lock(hashtextextended(p_original_id::text, 0));
        SELECT * INTO v_original
        FROM public.runtime_attention_outbox
        WHERE id = p_original_id;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'runtime-attention episode not found' USING ERRCODE = 'P0002';
        END IF;
        SELECT * INTO v_successor
        FROM public.runtime_attention_outbox
        WHERE manual_reissue_of = p_original_id;
        IF FOUND THEN
            RETURN QUERY SELECT p_original_id, v_successor.id,
                                v_successor.lifecycle_state, false;
            RETURN;
        END IF;
        IF v_original.source <> 'model_breaker'
           OR v_original.manual_reissue_of IS NOT NULL
           OR v_original.lifecycle_state <> 'uncertain' THEN
            RAISE EXCEPTION 'runtime-attention episode is not eligible for reissue'
                USING ERRCODE = '55000';
        END IF;
        IF EXISTS (
            SELECT 1 FROM public.runtime_attention_delivery_lease
            WHERE lease_name = 'runtime_attention_delivery'
              AND lease_token IS NOT NULL
              AND expires_at > clock_timestamp()
        ) THEN
            RAISE EXCEPTION 'runtime-attention delivery recovery is still active'
                USING ERRCODE = '55000';
        END IF;

        INSERT INTO public.runtime_attention_outbox (
            source, source_snapshot, payload, manual_reissue_of
        ) VALUES (
            'model_breaker',
            v_original.source_snapshot
                || jsonb_build_object('reissue_of', p_original_id::text),
            v_original.payload,
            p_original_id
        )
        ON CONFLICT (manual_reissue_of) WHERE manual_reissue_of IS NOT NULL DO NOTHING
        RETURNING * INTO v_successor;
        v_created := FOUND;
        IF NOT v_created THEN
            SELECT * INTO v_successor FROM public.runtime_attention_outbox
            WHERE manual_reissue_of = p_original_id;
        END IF;
        RETURN QUERY SELECT p_original_id, v_successor.id,
                            v_successor.lifecycle_state, v_created;
    END;
    $reissue_runtime_attention_episode$;

    ALTER TABLE public.runtime_attention_operator_control
        OWNER TO runtime_attention_outbox_owner;
    ALTER FUNCTION public.observe_runtime_attention_models()
        OWNER TO runtime_attention_outbox_owner;
    ALTER FUNCTION public.observe_runtime_attention_fleet_halt()
        OWNER TO runtime_attention_outbox_owner;
    ALTER FUNCTION public.reissue_runtime_attention_episode(UUID)
        OWNER TO runtime_attention_outbox_owner;
    REVOKE ALL PRIVILEGES ON TABLE public.runtime_attention_operator_control FROM PUBLIC;
    REVOKE ALL PRIVILEGES ON FUNCTION public.observe_runtime_attention_models() FROM PUBLIC;
    REVOKE ALL PRIVILEGES ON FUNCTION public.observe_runtime_attention_fleet_halt() FROM PUBLIC;
    REVOKE ALL PRIVILEGES ON FUNCTION public.reissue_runtime_attention_episode(UUID) FROM PUBLIC;
    EXECUTE format(
        'GRANT SELECT ON TABLE public.runtime_attention_operator_control TO %I',
        v_migration_role
    );
    EXECUTE format(
        'GRANT EXECUTE ON FUNCTION public.observe_runtime_attention_models() TO %I',
        v_migration_role
    );
    EXECUTE format(
        'GRANT EXECUTE ON FUNCTION public.observe_runtime_attention_fleet_halt() TO %I',
        v_migration_role
    );
    EXECUTE format(
        'GRANT EXECUTE ON FUNCTION public.reissue_runtime_attention_episode(UUID) TO %I',
        v_migration_role
    );
    EXECUTE format(
        'REVOKE ALL PRIVILEGES ON FUNCTION public.runtime_attention_upgrade_operator_v3() FROM %I',
        v_migration_role
    );
    -- The upgrader needs bootstrap authority while it creates and finalizes
    -- the v3 interface.  Once that one-shot work succeeds, fence both public
    -- entry points behind the dedicated no-login owner so a backup restore
    -- cannot leave either SECURITY DEFINER function running as the restoring
    -- login.  The finalizer reasserts this on later init-db reruns.
    ALTER FUNCTION public.runtime_attention_deactivate_operator_v3()
        OWNER TO runtime_attention_outbox_owner;
    ALTER FUNCTION public.runtime_attention_upgrade_operator_v3()
        OWNER TO runtime_attention_outbox_owner;
END;
$runtime_attention_operator_v3$;

CREATE OR REPLACE FUNCTION public.runtime_attention_deactivate_operator_v3()
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $runtime_attention_deactivate_operator_v3$
BEGIN
    IF NOT COALESCE((SELECT rolsuper FROM pg_roles WHERE rolname = session_user), false) THEN
        RAISE EXCEPTION 'runtime-attention operator rollback requires bootstrap superuser';
    END IF;
    UPDATE public.runtime_attention_operator_control SET reissue_enabled = false
    WHERE singleton;
END;
$runtime_attention_deactivate_operator_v3$;

REVOKE ALL PRIVILEGES ON FUNCTION public.runtime_attention_upgrade_operator_v3() FROM PUBLIC;
REVOKE ALL PRIVILEGES ON FUNCTION public.runtime_attention_deactivate_operator_v3() FROM PUBLIC;

DO $$
DECLARE
    v_migration_role NAME := COALESCE(
        NULLIF(current_setting('butlers.connecting_user', true), ''), 'butlers'
    )::name;
BEGIN
    IF to_regprocedure('public.reissue_runtime_attention_episode(uuid)') IS NULL THEN
        EXECUTE format(
            'GRANT EXECUTE ON FUNCTION public.runtime_attention_upgrade_operator_v3() TO %I',
            v_migration_role
        );
    ELSE
        EXECUTE format(
            'GRANT SELECT ON TABLE public.runtime_attention_operator_control TO %I',
            v_migration_role
        );
        EXECUTE format(
            'GRANT EXECUTE ON FUNCTION public.observe_runtime_attention_models() TO %I',
            v_migration_role
        );
        EXECUTE format(
            'GRANT EXECUTE ON FUNCTION public.observe_runtime_attention_fleet_halt() TO %I',
            v_migration_role
        );
        EXECUTE format(
            'GRANT EXECUTE ON FUNCTION public.reissue_runtime_attention_episode(UUID) TO %I',
            v_migration_role
        );
    END IF;
END;
$$;

-- REQ-butler-control-plane-liveness-007: owner attention for the independent
-- fleet-control and QA-patrol-overdue conditions.  Like v3 this is a
-- privileged, versioned upgrader: the migration login only invokes it once,
-- and afterwards holds nothing but the content-blind condition projection.
-- Switchboard's role (the Dashboard observer's role view) is the only
-- producer; the existing fenced worker delivers the rows it appends.
CREATE OR REPLACE FUNCTION public.runtime_attention_upgrade_condition_v4()
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $runtime_attention_condition_v4$
DECLARE
    v_migration_role NAME;
BEGIN
    SELECT migration_role INTO v_migration_role
    FROM runtime_attention_admin.bootstrap_configuration
    WHERE singleton;
    IF v_migration_role IS NULL
       OR to_regclass('public.runtime_attention_outbox') IS NULL
       OR to_regclass('public.runtime_attention_delivery_lease') IS NULL
       OR to_regclass('public.runtime_attention_operator_control') IS NULL
       OR to_regclass('public.infra_conditions') IS NULL THEN
        RAISE EXCEPTION
            'runtime-attention condition upgrade requires the v3 outbox and condition ledger';
    END IF;
    IF NOT COALESCE((SELECT rolsuper FROM pg_roles WHERE rolname = session_user), false)
       AND session_user <> v_migration_role THEN
        RAISE EXCEPTION 'runtime-attention condition upgrade requires its configured migration role';
    END IF;

    CREATE TABLE IF NOT EXISTS public.runtime_attention_condition_control (
        singleton BOOLEAN PRIMARY KEY DEFAULT true CHECK (singleton),
        interface_version INTEGER NOT NULL CHECK (interface_version = 4),
        producer_enabled BOOLEAN NOT NULL
    );
    INSERT INTO public.runtime_attention_condition_control (
        singleton, interface_version, producer_enabled
    ) VALUES (true, 4, true)
    ON CONFLICT (singleton) DO UPDATE SET
        interface_version = 4,
        producer_enabled = true;

    -- The condition-side emission marker.  Outbox rows age out after their
    -- retention window; this row does not, so a still-active condition keeps
    -- its emitted episode identity and last verified delivery category and is
    -- never mistaken for an unpaged episode.  No FK: the outbox row it names
    -- may be gone.
    CREATE TABLE IF NOT EXISTS public.runtime_attention_condition_episodes (
        condition_id UUID PRIMARY KEY,
        condition_kind TEXT NOT NULL
            CHECK (condition_kind IN ('fleet_control', 'qa_patrol_overdue')),
        episode_id UUID NOT NULL UNIQUE,
        last_delivery_state TEXT NOT NULL
            CHECK (last_delivery_state IN ('pending', 'sending', 'sent', 'failed', 'uncertain')),
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    );

    ALTER TABLE public.runtime_attention_outbox
        DROP CONSTRAINT IF EXISTS runtime_attention_outbox_source_check,
        DROP CONSTRAINT IF EXISTS ck_runtime_attention_outbox_source,
        ADD CONSTRAINT ck_runtime_attention_outbox_source CHECK (
            source IN ('model_breaker', 'fleet_halt', 'control_plane_condition')
        ),
        DROP CONSTRAINT ck_runtime_attention_outbox_source_edge,
        ADD CONSTRAINT ck_runtime_attention_outbox_source_edge CHECK (
            (manual_reissue_of IS NULL AND source = 'model_breaker'
                AND triggering_attempt_id IS NOT NULL AND fleet_halt_month IS NULL)
            OR (manual_reissue_of IS NULL AND source = 'fleet_halt'
                AND triggering_attempt_id IS NULL AND fleet_halt_month IS NOT NULL)
            OR (manual_reissue_of IS NULL AND source = 'control_plane_condition'
                AND triggering_attempt_id IS NULL AND fleet_halt_month IS NULL)
            OR (manual_reissue_of IS NOT NULL
                AND triggering_attempt_id IS NULL AND fleet_halt_month IS NULL)
        ),
        -- v3's three branches verbatim, plus one fixed condition projection:
        -- the ledger row id, its fixed kind, and when it was first detected.
        -- No summary, daemon name, endpoint, or condition metadata.
        DROP CONSTRAINT ck_runtime_attention_outbox_snapshot_allowlist,
        ADD CONSTRAINT ck_runtime_attention_outbox_snapshot_allowlist CHECK (
            (manual_reissue_of IS NULL AND source = 'model_breaker'
                AND source_snapshot ?& ARRAY[
                    'catalog_entry_id', 'alias', 'model_id',
                    'triggering_attempt_id', 'consecutive_failures'
                ]
                AND source_snapshot - ARRAY[
                    'catalog_entry_id', 'alias', 'model_id',
                    'triggering_attempt_id', 'consecutive_failures'
                ] = '{}'::jsonb)
            OR (manual_reissue_of IS NULL AND source = 'fleet_halt'
                AND source_snapshot ?& ARRAY['month', 'denied_count', 'first_denied_at']
                AND source_snapshot - ARRAY['month', 'denied_count', 'first_denied_at']
                    = '{}'::jsonb)
            OR (manual_reissue_of IS NOT NULL AND source = 'model_breaker'
                AND source_snapshot ?& ARRAY[
                    'catalog_entry_id', 'alias', 'model_id', 'triggering_attempt_id',
                    'consecutive_failures', 'reissue_of'
                ]
                AND source_snapshot - ARRAY[
                    'catalog_entry_id', 'alias', 'model_id', 'triggering_attempt_id',
                    'consecutive_failures', 'reissue_of'
                ] = '{}'::jsonb)
            OR (manual_reissue_of IS NULL AND source = 'control_plane_condition'
                AND source_snapshot ?& ARRAY['condition_id', 'condition_kind', 'first_detected_at']
                AND source_snapshot - ARRAY['condition_id', 'condition_kind', 'first_detected_at']
                    = '{}'::jsonb
                AND source_snapshot->>'condition_kind' IN ('fleet_control', 'qa_patrol_overdue'))
        ),
        DROP CONSTRAINT ck_runtime_attention_outbox_payload_allowlist,
        ADD CONSTRAINT ck_runtime_attention_outbox_payload_allowlist CHECK (
            (manual_reissue_of IS NULL AND source = 'model_breaker'
                AND payload ?& ARRAY['classification', 'consecutive_failures', 'door']
                AND payload - ARRAY['classification', 'consecutive_failures', 'door']
                    = '{}'::jsonb)
            OR (manual_reissue_of IS NULL AND source = 'fleet_halt'
                AND payload ?& ARRAY['classification', 'door']
                AND payload - ARRAY['classification', 'door'] = '{}'::jsonb)
            OR (manual_reissue_of IS NOT NULL AND source = 'model_breaker'
                AND payload ?& ARRAY['classification', 'consecutive_failures', 'door']
                AND payload - ARRAY['classification', 'consecutive_failures', 'door']
                    = '{}'::jsonb)
            OR (manual_reissue_of IS NULL AND source = 'control_plane_condition'
                AND payload ?& ARRAY['classification', 'door']
                AND payload - ARRAY['classification', 'door'] = '{}'::jsonb
                AND (payload->>'classification', payload->>'door') IN (
                    ('fleet_control_unhealthy', '/system'),
                    ('qa_patrol_overdue', '/system')
                ))
        );
    CREATE UNIQUE INDEX IF NOT EXISTS ux_runtime_attention_outbox_control_plane_condition
        ON public.runtime_attention_outbox ((source_snapshot->>'condition_id'))
        WHERE source = 'control_plane_condition' AND manual_reissue_of IS NULL;

    -- Both v4 definers resolve names with pg_catalog and pg_temp only, and
    -- every relation below is schema-qualified.  The migration login can
    -- CREATE in public, so a public search_path would let it plant a better
    -- overload (e.g. public.hashtextextended(text, integer)) that then runs as
    -- runtime_attention_outbox_owner.
    CREATE OR REPLACE FUNCTION public.append_runtime_attention_condition(p_condition_id UUID)
    RETURNS UUID
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
    AS $append_runtime_attention_condition$
    DECLARE
        -- The producer-owned initial attention grace.  The observer cycles
        -- every half TTL, so an append lands well inside the ten-minute bound
        -- while a single transient failing cycle cannot page the owner.
        v_attention_grace CONSTANT INTERVAL := interval '5 minutes';
        v_enabled BOOLEAN;
        v_marker public.runtime_attention_condition_episodes%ROWTYPE;
        v_condition RECORD;
        v_kind TEXT;
        v_episode_id UUID;
        v_state TEXT;
    BEGIN
        IF current_setting('role', true) IS DISTINCT FROM 'butler_switchboard_rw' THEN
            RAISE EXCEPTION 'runtime-attention condition producer requires SET ROLE butler_switchboard_rw'
                USING ERRCODE = '42501';
        END IF;
        SELECT producer_enabled INTO v_enabled
        FROM public.runtime_attention_condition_control WHERE singleton;
        IF NOT COALESCE(v_enabled, false) THEN
            RETURN NULL;
        END IF;

        PERFORM pg_advisory_xact_lock(
            hashtextextended('runtime_attention_condition:' || p_condition_id::text, 0::bigint)
        );
        -- Emitted once, forever.  Only refresh the retained delivery category
        -- while the outbox row still exists; never mint a successor.
        SELECT * INTO v_marker
        FROM public.runtime_attention_condition_episodes
        WHERE condition_id = p_condition_id;
        IF FOUND THEN
            SELECT lifecycle_state INTO v_state
            FROM public.runtime_attention_outbox WHERE id = v_marker.episode_id;
            IF v_state IS NOT NULL AND v_state IS DISTINCT FROM v_marker.last_delivery_state THEN
                UPDATE public.runtime_attention_condition_episodes
                SET last_delivery_state = v_state, updated_at = now()
                WHERE condition_id = p_condition_id;
            END IF;
            RETURN v_marker.episode_id;
        END IF;

        SELECT source, fingerprint, state, first_detected_at INTO v_condition
        FROM public.infra_conditions WHERE id = p_condition_id;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'runtime-attention condition not found' USING ERRCODE = 'P0002';
        END IF;
        -- Fixed server-side identities (butlers.core.fleet_conditions).  The
        -- stopped-by-policy QA identity is an intentional hold, not a page.
        v_kind := CASE
            WHEN v_condition.source = 'control_plane_fleet'
             AND v_condition.fingerprint
                 = '72d8afdcf22a218132518788e87ecc64113b4d45b07616a628b840f985f9e799'
                THEN 'fleet_control'
            WHEN v_condition.source = 'qa_patrol_assurance'
             AND v_condition.fingerprint
                 = 'd3273e18ff648f040725c226cbde2317c3a20a06b2f7355186bc7e43979fbff2'
                THEN 'qa_patrol_overdue'
        END;
        IF v_kind IS NULL THEN
            RAISE EXCEPTION 'runtime-attention condition is not an owner-attention identity'
                USING ERRCODE = '22023';
        END IF;
        IF v_condition.state NOT IN ('open', 'aging')
           OR v_condition.first_detected_at > clock_timestamp() - v_attention_grace THEN
            RETURN NULL;
        END IF;

        INSERT INTO public.runtime_attention_outbox (source, source_snapshot, payload)
        VALUES (
            'control_plane_condition',
            jsonb_build_object(
                'condition_id', p_condition_id::text,
                'condition_kind', v_kind,
                'first_detected_at', v_condition.first_detected_at
            ),
            jsonb_build_object(
                'classification',
                CASE v_kind
                    WHEN 'fleet_control' THEN 'fleet_control_unhealthy'
                    ELSE 'qa_patrol_overdue'
                END,
                'door', '/system'
            )
        )
        ON CONFLICT ((source_snapshot->>'condition_id'))
            WHERE source = 'control_plane_condition' AND manual_reissue_of IS NULL
            DO NOTHING
        RETURNING id, lifecycle_state INTO v_episode_id, v_state;
        IF v_episode_id IS NULL THEN
            SELECT id, lifecycle_state INTO v_episode_id, v_state
            FROM public.runtime_attention_outbox
            WHERE source = 'control_plane_condition'
              AND manual_reissue_of IS NULL
              AND source_snapshot->>'condition_id' = p_condition_id::text;
        END IF;
        INSERT INTO public.runtime_attention_condition_episodes (
            condition_id, condition_kind, episode_id, last_delivery_state
        ) VALUES (p_condition_id, v_kind, v_episode_id, v_state)
        ON CONFLICT (condition_id) DO NOTHING;
        RETURN v_episode_id;
    END;
    $append_runtime_attention_condition$;

    CREATE OR REPLACE FUNCTION public.observe_runtime_attention_conditions()
    RETURNS TABLE (
        condition_id UUID,
        condition_kind TEXT,
        episode_id UUID,
        lifecycle_state TEXT,
        outbox_retained BOOLEAN,
        created_at TIMESTAMPTZ,
        updated_at TIMESTAMPTZ,
        delivered_at TIMESTAMPTZ,
        delivery_error_class TEXT,
        delivery_error_detail TEXT,
        delivery_worker_live BOOLEAN
    )
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
    AS $observe_runtime_attention_conditions$
    BEGIN
        IF COALESCE(current_setting('role', true), 'none') <> 'none' THEN
            RAISE EXCEPTION 'runtime-attention operator observation forbids SET ROLE'
                USING ERRCODE = '42501';
        END IF;
        RETURN QUERY
        SELECT marker.condition_id,
               marker.condition_kind,
               marker.episode_id,
               COALESCE(episode.lifecycle_state, marker.last_delivery_state),
               episode.id IS NOT NULL,
               marker.created_at,
               COALESCE(episode.updated_at, marker.updated_at),
               episode.delivered_at,
               episode.delivery_error_class,
               episode.delivery_error_detail,
               EXISTS (
                   SELECT 1 FROM public.runtime_attention_delivery_lease AS lease
                   WHERE lease.lease_name = 'runtime_attention_delivery'
                     AND lease.lease_token IS NOT NULL
                     AND lease.expires_at > clock_timestamp()
               )
        FROM public.runtime_attention_condition_episodes AS marker
        LEFT JOIN public.runtime_attention_outbox AS episode ON episode.id = marker.episode_id
        ORDER BY marker.created_at DESC, marker.condition_id;
    END;
    $observe_runtime_attention_conditions$;

    GRANT SELECT ON TABLE public.infra_conditions TO runtime_attention_outbox_owner;
    ALTER TABLE public.runtime_attention_condition_control
        OWNER TO runtime_attention_outbox_owner;
    ALTER TABLE public.runtime_attention_condition_episodes
        OWNER TO runtime_attention_outbox_owner;
    ALTER TABLE public.runtime_attention_condition_episodes ENABLE ROW LEVEL SECURITY;
    ALTER TABLE public.runtime_attention_condition_episodes FORCE ROW LEVEL SECURITY;
    DROP POLICY IF EXISTS runtime_attention_condition_episodes_owner
        ON public.runtime_attention_condition_episodes;
    CREATE POLICY runtime_attention_condition_episodes_owner
        ON public.runtime_attention_condition_episodes
        FOR ALL TO runtime_attention_outbox_owner USING (true) WITH CHECK (true);
    ALTER FUNCTION public.append_runtime_attention_condition(UUID)
        OWNER TO runtime_attention_outbox_owner;
    ALTER FUNCTION public.observe_runtime_attention_conditions()
        OWNER TO runtime_attention_outbox_owner;
    REVOKE ALL PRIVILEGES ON TABLE public.runtime_attention_condition_control FROM PUBLIC;
    REVOKE ALL PRIVILEGES ON TABLE public.runtime_attention_condition_episodes FROM PUBLIC;
    REVOKE ALL PRIVILEGES ON FUNCTION public.append_runtime_attention_condition(UUID) FROM PUBLIC;
    REVOKE ALL PRIVILEGES ON FUNCTION public.observe_runtime_attention_conditions() FROM PUBLIC;
    GRANT EXECUTE ON FUNCTION public.append_runtime_attention_condition(UUID)
        TO butler_switchboard_rw;
    EXECUTE format(
        'GRANT SELECT ON TABLE public.runtime_attention_condition_control TO %I',
        v_migration_role
    );
    EXECUTE format(
        'GRANT EXECUTE ON FUNCTION public.observe_runtime_attention_conditions() TO %I',
        v_migration_role
    );
    EXECUTE format(
        'REVOKE ALL PRIVILEGES ON FUNCTION public.runtime_attention_upgrade_condition_v4() FROM %I',
        v_migration_role
    );
    -- Fence both entry points behind the no-login owner once the one-shot
    -- DDL has run, exactly as v3 does; the finalizer reasserts it on reruns.
    ALTER FUNCTION public.runtime_attention_deactivate_condition_v4()
        OWNER TO runtime_attention_outbox_owner;
    ALTER FUNCTION public.runtime_attention_upgrade_condition_v4()
        OWNER TO runtime_attention_outbox_owner;
END;
$runtime_attention_condition_v4$;

-- Rollback stops new appends only.  Emitted rows, markers, and their delivery
-- truth stay; a re-enable cannot re-page a condition that already has a marker.
CREATE OR REPLACE FUNCTION public.runtime_attention_deactivate_condition_v4()
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $runtime_attention_deactivate_condition_v4$
BEGIN
    IF NOT COALESCE((SELECT rolsuper FROM pg_roles WHERE rolname = session_user), false) THEN
        RAISE EXCEPTION 'runtime-attention condition rollback requires bootstrap superuser';
    END IF;
    UPDATE public.runtime_attention_condition_control SET producer_enabled = false
    WHERE singleton;
END;
$runtime_attention_deactivate_condition_v4$;

REVOKE ALL PRIVILEGES ON FUNCTION public.runtime_attention_upgrade_condition_v4() FROM PUBLIC;
REVOKE ALL PRIVILEGES ON FUNCTION public.runtime_attention_deactivate_condition_v4() FROM PUBLIC;

DO $$
DECLARE
    v_migration_role NAME := COALESCE(
        NULLIF(current_setting('butlers.connecting_user', true), ''), 'butlers'
    )::name;
BEGIN
    IF to_regprocedure('public.append_runtime_attention_condition(uuid)') IS NULL THEN
        EXECUTE format(
            'GRANT EXECUTE ON FUNCTION public.runtime_attention_upgrade_condition_v4() TO %I',
            v_migration_role
        );
    ELSE
        EXECUTE format(
            'GRANT SELECT ON TABLE public.runtime_attention_condition_control TO %I',
            v_migration_role
        );
        EXECUTE format(
            'GRANT EXECUTE ON FUNCTION public.observe_runtime_attention_conditions() TO %I',
            v_migration_role
        );
    END IF;
END;
$$;

-- bu-giazn6: the condition marker's last_delivery_state must follow every
-- delivery transition, not only those the controller happens to observe while
-- a condition is still active, so it stays truthful after the outbox row is
-- gone.  One AFTER UPDATE trigger on the outbox covers every writer (the
-- Switchboard worker's claim, terminal, and fencing UPDATEs) in the same
-- transaction; the worker role itself gains no privilege on the marker.  The
-- v4 append's refresh branch stays as a no-op fallback: with the trigger
-- installed the marker already equals the outbox state, and after a rollback
-- it restores the v4 behaviour exactly.
CREATE OR REPLACE FUNCTION public.runtime_attention_upgrade_condition_marker_v5()
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $runtime_attention_condition_marker_v5$
DECLARE
    v_migration_role NAME;
BEGIN
    SELECT migration_role INTO v_migration_role
    FROM runtime_attention_admin.bootstrap_configuration
    WHERE singleton;
    IF v_migration_role IS NULL
       OR to_regclass('public.runtime_attention_outbox') IS NULL
       OR to_regclass('public.runtime_attention_condition_episodes') IS NULL THEN
        RAISE EXCEPTION
            'runtime-attention condition marker upgrade requires the v4 condition marker';
    END IF;
    IF NOT COALESCE((SELECT rolsuper FROM pg_roles WHERE rolname = session_user), false)
       AND session_user <> v_migration_role THEN
        RAISE EXCEPTION
            'runtime-attention condition marker upgrade requires its configured migration role';
    END IF;

    -- Owner-run: only the no-login outbox owner (the marker's sole RLS
    -- principal) writes the marker.  The body schema-qualifies its relation.
    CREATE OR REPLACE FUNCTION public.runtime_attention_sync_condition_marker()
    RETURNS trigger
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
    AS $runtime_attention_sync_condition_marker$
    BEGIN
        UPDATE public.runtime_attention_condition_episodes
        SET last_delivery_state = NEW.lifecycle_state, updated_at = now()
        WHERE episode_id = NEW.id
          AND last_delivery_state IS DISTINCT FROM NEW.lifecycle_state;
        RETURN NULL;
    END;
    $runtime_attention_sync_condition_marker$;
    ALTER FUNCTION public.runtime_attention_sync_condition_marker()
        OWNER TO runtime_attention_outbox_owner;
    REVOKE ALL PRIVILEGES ON FUNCTION public.runtime_attention_sync_condition_marker()
        FROM PUBLIC;

    DROP TRIGGER IF EXISTS runtime_attention_condition_marker_sync_trigger
        ON public.runtime_attention_outbox;
    CREATE TRIGGER runtime_attention_condition_marker_sync_trigger
        AFTER UPDATE OF lifecycle_state ON public.runtime_attention_outbox
        FOR EACH ROW
        WHEN (NEW.source = 'control_plane_condition'
              AND NEW.lifecycle_state IS DISTINCT FROM OLD.lifecycle_state)
        EXECUTE FUNCTION public.runtime_attention_sync_condition_marker();

    -- Converge markers left stale before the trigger existed.  Idempotent.
    UPDATE public.runtime_attention_condition_episodes AS marker
    SET last_delivery_state = episode.lifecycle_state, updated_at = now()
    FROM public.runtime_attention_outbox AS episode
    WHERE episode.id = marker.episode_id
      AND marker.last_delivery_state IS DISTINCT FROM episode.lifecycle_state;

    EXECUTE format(
        'REVOKE ALL PRIVILEGES ON FUNCTION public.runtime_attention_upgrade_condition_marker_v5() FROM %I',
        v_migration_role
    );
    ALTER FUNCTION public.runtime_attention_deactivate_condition_marker_v5()
        OWNER TO runtime_attention_outbox_owner;
    ALTER FUNCTION public.runtime_attention_upgrade_condition_marker_v5()
        OWNER TO runtime_attention_outbox_owner;
END;
$runtime_attention_condition_marker_v5$;

-- Rollback removes the trigger and its function and keeps every marker row
-- and its last recorded delivery category.  Unlike the v4 deactivator it is
-- not a definer: it runs with the calling bootstrap superuser's authority so it
-- can also hand the upgrader back to the bootstrap and re-offer it, making a
-- later re-upgrade a plain migration step.
CREATE OR REPLACE FUNCTION public.runtime_attention_deactivate_condition_marker_v5()
RETURNS void
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = pg_catalog, pg_temp
AS $runtime_attention_deactivate_condition_marker_v5$
DECLARE
    v_migration_role NAME;
    v_bootstrap_owner NAME;
BEGIN
    IF NOT COALESCE((SELECT rolsuper FROM pg_roles WHERE rolname = current_user), false) THEN
        RAISE EXCEPTION 'runtime-attention condition marker rollback requires bootstrap superuser'
            USING ERRCODE = '42501';
    END IF;
    IF to_regclass('public.runtime_attention_outbox') IS NOT NULL THEN
        DROP TRIGGER IF EXISTS runtime_attention_condition_marker_sync_trigger
            ON public.runtime_attention_outbox;
    END IF;
    DROP FUNCTION IF EXISTS public.runtime_attention_sync_condition_marker();

    SELECT migration_role INTO v_migration_role
    FROM runtime_attention_admin.bootstrap_configuration
    WHERE singleton;
    SELECT pg_get_userbyid(nspowner) INTO v_bootstrap_owner
    FROM pg_namespace
    WHERE nspname = 'runtime_attention_admin';
    IF v_bootstrap_owner IS NOT NULL THEN
        EXECUTE format(
            'ALTER FUNCTION public.runtime_attention_upgrade_condition_marker_v5() OWNER TO %I',
            v_bootstrap_owner
        );
    END IF;
    IF v_migration_role IS NOT NULL THEN
        EXECUTE format(
            'GRANT EXECUTE ON FUNCTION public.runtime_attention_upgrade_condition_marker_v5() TO %I',
            v_migration_role
        );
    END IF;
END;
$runtime_attention_deactivate_condition_marker_v5$;

REVOKE ALL PRIVILEGES ON FUNCTION public.runtime_attention_upgrade_condition_marker_v5() FROM PUBLIC;
REVOKE ALL PRIVILEGES ON FUNCTION public.runtime_attention_deactivate_condition_marker_v5() FROM PUBLIC;

DO $$
DECLARE
    v_migration_role NAME := COALESCE(
        NULLIF(current_setting('butlers.connecting_user', true), ''), 'butlers'
    )::name;
BEGIN
    -- Bootstrap-owned until used, as v4: a rollback removes the installed
    -- function, so hand the upgrader back to the bootstrap and re-offer it.
    IF to_regprocedure('public.runtime_attention_sync_condition_marker()') IS NULL THEN
        EXECUTE format(
            'ALTER FUNCTION public.runtime_attention_upgrade_condition_marker_v5() OWNER TO %I',
            current_user
        );
        EXECUTE format(
            'GRANT EXECUTE ON FUNCTION public.runtime_attention_upgrade_condition_marker_v5() TO %I',
            v_migration_role
        );
    END IF;
END;
$$;

RESET ROLE;

-- ── Runtime-attention outbox bootstrap boundary ────────────────────────────
--
-- Runtime-attention is intentionally inert at this point: this boundary only
-- represents server-derived, durable episodes.  The later Switchboard worker
-- owns claiming and delivery.  ``init-db`` gives legacy public tables broad
-- development grants above, so this finalizer runs *after* that baseline on
-- every bootstrap/rerun and repairs the exceptional function-only boundary.

DO $$
DECLARE
    v_migration_role NAME := COALESCE(
        NULLIF(current_setting('butlers.connecting_user', true), ''),
        'butlers'
    )::name;
    v_schema_owner NAME;
    v_schema_owner_is_superuser BOOLEAN;
    v_owner OID;
    v_owner_is_safe BOOLEAN;
BEGIN
    IF current_user::name = v_migration_role THEN
        RAISE EXCEPTION
            'runtime-attention bootstrap cannot run as the shared migration role';
    END IF;
    IF NOT COALESCE(
        (SELECT rolsuper FROM pg_roles WHERE rolname = current_user),
        false
    ) THEN
        RAISE EXCEPTION 'runtime-attention bootstrap requires a cluster superuser';
    END IF;

    SELECT owner_role.rolname, owner_role.rolsuper
    INTO v_schema_owner, v_schema_owner_is_superuser
    FROM pg_namespace AS admin_schema
    JOIN pg_roles AS owner_role ON owner_role.oid = admin_schema.nspowner
    WHERE admin_schema.nspname = 'runtime_attention_admin';
    IF v_schema_owner IS NULL THEN
        EXECUTE format('CREATE SCHEMA %I AUTHORIZATION %I', 'runtime_attention_admin', current_user);
    ELSIF NOT COALESCE(v_schema_owner_is_superuser, false) THEN
        RAISE EXCEPTION
            'runtime-attention admin schema is not owned by a trusted bootstrap superuser';
    ELSE
        -- A different superuser may perform a later rerun, but all retained
        -- bootstrap objects stay owned by the first proven bootstrap owner.
        EXECUTE format('SET ROLE %I', v_schema_owner);
    END IF;

    SELECT oid INTO v_owner
    FROM pg_roles
    WHERE rolname = 'runtime_attention_outbox_owner';
    IF v_owner IS NULL THEN
        CREATE ROLE runtime_attention_outbox_owner
            NOLOGIN NOINHERIT NOSUPERUSER NOCREATEROLE NOCREATEDB NOREPLICATION NOBYPASSRLS;
    ELSE
        SELECT NOT rolcanlogin
               AND NOT rolinherit
               AND NOT rolsuper
               AND NOT rolcreaterole
               AND NOT rolcreatedb
               AND NOT rolreplication
               AND NOT rolbypassrls
               AND NOT EXISTS (
                    SELECT 1
                    FROM pg_auth_members
                    WHERE roleid = v_owner OR member = v_owner
               )
        INTO v_owner_is_safe
        FROM pg_roles
        WHERE oid = v_owner;
        IF NOT COALESCE(v_owner_is_safe, false) THEN
            RAISE EXCEPTION
                'runtime-attention outbox owner is untrusted or has runtime membership';
        END IF;
    END IF;
END;
$$;

REVOKE ALL PRIVILEGES ON SCHEMA runtime_attention_admin FROM PUBLIC;

DO $$
DECLARE
    v_bootstrap_owner OID;
    v_existing_owner OID;
BEGIN
    SELECT nspowner INTO v_bootstrap_owner
    FROM pg_namespace
    WHERE nspname = 'runtime_attention_admin';
    SELECT relation.relowner INTO v_existing_owner
    FROM pg_class AS relation
    JOIN pg_namespace AS admin_schema ON admin_schema.oid = relation.relnamespace
    WHERE admin_schema.nspname = 'runtime_attention_admin'
      AND relation.relname = 'bootstrap_configuration'
      AND relation.relkind = 'r';
    IF v_existing_owner IS NOT NULL AND v_existing_owner <> v_bootstrap_owner THEN
        RAISE EXCEPTION
            'runtime-attention bootstrap configuration is not owned by the bootstrap role';
    END IF;
    IF EXISTS (
        SELECT 1
        FROM pg_proc AS admin_function
        JOIN pg_namespace AS admin_schema ON admin_schema.oid = admin_function.pronamespace
        WHERE admin_schema.nspname = 'runtime_attention_admin'
          AND admin_function.proname IN (
              'finalize_interface',
              'install_interface',
              'rollback_interface',
              'upgrade_producers_v2',
              'deactivate_producers_v2',
              'install_legacy_debounce_marker',
              'install_fleet_halt_producer_v2',
              'finalize_condition_marker_v5'
          )
          AND admin_function.pronargs = 0
          AND admin_function.proowner <> v_bootstrap_owner
    ) THEN
        RAISE EXCEPTION
            'runtime-attention admin interface function is not owned by the bootstrap role';
    END IF;
END;
$$;

CREATE TABLE IF NOT EXISTS runtime_attention_admin.bootstrap_configuration (
    singleton BOOLEAN PRIMARY KEY DEFAULT true CHECK (singleton),
    migration_role NAME NOT NULL,
    bootstrap_role NAME NOT NULL,
    interface_version INTEGER NOT NULL DEFAULT 1 CHECK (interface_version IN (1, 2)),
    producers_enabled BOOLEAN NOT NULL DEFAULT false,
    producer_activated_at TIMESTAMPTZ
);
ALTER TABLE runtime_attention_admin.bootstrap_configuration
    ADD COLUMN IF NOT EXISTS interface_version INTEGER NOT NULL DEFAULT 1
        CHECK (interface_version IN (1, 2)),
    ADD COLUMN IF NOT EXISTS producers_enabled BOOLEAN NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS producer_activated_at TIMESTAMPTZ;
-- ADD COLUMN IF NOT EXISTS skips its entire subcommand once the column exists,
-- CHECK included, so databases already carried through the unconstrained ALTER
-- can only be converged by installing the constraint explicitly. PostgreSQL has
-- no ADD CONSTRAINT IF NOT EXISTS, hence the catalog guard.
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint AS version_constraint
        JOIN pg_attribute AS constrained_column
          ON constrained_column.attrelid = version_constraint.conrelid
         AND constrained_column.attnum = ANY (version_constraint.conkey)
        WHERE version_constraint.conrelid
                  = 'runtime_attention_admin.bootstrap_configuration'::regclass
          AND version_constraint.contype = 'c'
          AND constrained_column.attname = 'interface_version'
    ) THEN
        ALTER TABLE runtime_attention_admin.bootstrap_configuration
            ADD CONSTRAINT bootstrap_configuration_interface_version_check
            CHECK (interface_version IN (1, 2));
    END IF;
END;
$$;
REVOKE ALL PRIVILEGES ON TABLE runtime_attention_admin.bootstrap_configuration FROM PUBLIC;

INSERT INTO runtime_attention_admin.bootstrap_configuration (
    singleton,
    migration_role,
    bootstrap_role
)
VALUES (
    true,
    COALESCE(NULLIF(current_setting('butlers.connecting_user', true), ''), 'butlers')::name,
    (
        SELECT bootstrap_owner.rolname::name
        FROM pg_namespace AS admin_schema
        JOIN pg_roles AS bootstrap_owner ON bootstrap_owner.oid = admin_schema.nspowner
        WHERE admin_schema.nspname = 'runtime_attention_admin'
    )
)
ON CONFLICT (singleton) DO UPDATE SET
    bootstrap_role = EXCLUDED.bootstrap_role;

-- A replay naming a different login must not re-point the pin silently; the opt-in
-- rotation (butlers.rotate_migration_role_from) already moved it before this point.
DO $pin_runtime_attention_admin$
BEGIN
    IF EXISTS (
        SELECT FROM runtime_attention_admin.bootstrap_configuration
        WHERE singleton
          AND migration_role <> COALESCE(
              NULLIF(current_setting('butlers.connecting_user', true), ''), 'butlers')::name
    ) THEN
        RAISE EXCEPTION 'runtime_attention_admin bootstrap configuration differs';
    END IF;
END
$pin_runtime_attention_admin$;

-- Single source of truth for the legacy debounce-marker planter's body.
--
-- The body cannot live only in upgrade_producers_v2: that upgrader is invoked
-- once, by core_199, and never re-runs on a database already at version 2, so a
-- literal edited there reaches fresh bootstraps only.  finalize_interface does
-- re-run -- scripts/init-db.sql calls it on every rerun of an installed
-- database -- so it adopts this definition too, and fresh and pre-existing
-- databases converge on one body by construction rather than by review.
--
-- CREATE OR REPLACE preserves the function's OID, owner, and ACL, so the
-- trigger stays bound and the finalizer's ownership work is not undone.
CREATE OR REPLACE FUNCTION runtime_attention_admin.install_legacy_debounce_marker()
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $runtime_attention_install_legacy_debounce_marker$
BEGIN
    -- Plants the debounce markers that make a pre-v2 runtime suppress its own
    -- runtime-attention sends.  Read the next paragraph before trusting the name
    -- of anything in this block.
    --
    -- THIS BLOCKS NOTHING.  It is a BEFORE INSERT trigger that returns NEW
    -- unconditionally, so every row it sees is inserted; it has no reject path
    -- and no ingress gate.  Its entire effect is to write at most one
    -- public.audit_log row.  It was previously called
    -- runtime_attention_legacy_producer_fence and wrote actor
    -- 'runtime_attention_cutover_fence' with a note of 'blocked_old_binary';
    -- two reviewers independently read that name plus SECURITY DEFINER and
    -- concluded an enforcement boundary existed here, which is why it was
    -- renamed (bu-kww1r) and why the audit vocabulary followed (bu-95gq7).
    -- Behaviour is unchanged; audit_log rows written before bu-95gq7 keep the
    -- old actor and note, so any query over them must accept both.
    --
    -- The real mechanism is cooperative self-suppression.  The retired
    -- model_breaker_attention and fleet_halt_attention helpers each debounced on
    --     SELECT ... FROM public.audit_log WHERE target = $1 AND action = $2
    --     ORDER BY ts DESC LIMIT 1
    -- with NO actor filter, so a row planted here under a different actor still
    -- satisfies their lookup and they skip before transport.  The old binary
    -- suppresses itself; nothing in the database compels it.
    --
    -- That holds only while an old binary honours its own debounce, so it fails
    -- in at least four ways that a real fence would not:
    --   * a producer that never performs the lookup is entirely unaffected;
    --   * both helpers failed OPEN on any lookup error -- they treated a failed
    --     debounce read as "not yet notified" and sent anyway;
    --   * the breaker debounce expired after a 15-minute cooldown, so this
    --     suppresses re-notification for a window, not permanently;
    --   * the ceiling debounce only matched within the same UTC month.
    -- Both helpers were retired in #3742 and no longer exist in this repository,
    -- so in the current tree nothing reads these markers at all.  They matter
    -- only against a deployed binary older than that commit.
    CREATE OR REPLACE FUNCTION public.runtime_attention_plant_legacy_debounce_marker()
    RETURNS trigger
    LANGUAGE plpgsql
    -- SECURITY DEFINER is retained deliberately, and not for capability: the
    -- canonical butler_*_rw roles already hold INSERT on public.audit_log via the
    -- broad public-schema grant above, so the invoker could write this row itself.
    -- It earns its keep as blast-radius isolation.  This runs BEFORE INSERT on
    -- model_dispatch_attempts, so a failed marker write aborts the dispatch-attempt
    -- INSERT with it.  Executing as the NOLOGIN, non-inherit
    -- runtime_attention_outbox_owner decouples the marker from the invoker's
    -- grants, so tightening that broad public-schema grant -- exactly what the ACL
    -- finalizer exists to do -- cannot turn this into a fleet-wide failure to
    -- record dispatch attempts.  core_199's catalog proof also asserts prosecdef.
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
    AS $runtime_attention_plant_legacy_debounce_marker_v2$
    DECLARE
        v_active_role TEXT := COALESCE(current_setting('role', true), '');
    BEGIN
        IF v_active_role = ANY (ARRAY[
            'butler_chronicler_rw', 'butler_concierge_rw', 'butler_education_rw',
            'butler_finance_rw', 'butler_general_rw', 'butler_health_rw', 'butler_home_rw',
            'butler_lifestyle_rw', 'butler_messenger_rw', 'butler_qa_rw', 'butler_relationship_rw',
            'butler_switchboard_rw', 'butler_travel_rw'
        ]) AND COALESCE(
            current_setting('butlers.runtime_attention_producer_abi', true), ''
        ) <> '2' THEN
            IF NEW.outcome = 'runtime_failure' THEN
                -- (target, action) are the load-bearing pair -- they are what
                -- the retired helper's debounce matched on.  This note is read
                -- by nobody, so bu-95gq7 was free to replace the previous
                -- 'blocked_old_binary' with something that does not claim an
                -- enforcement that never existed.
                INSERT INTO public.audit_log (actor, action, target, note)
                VALUES (
                    'runtime_attention_legacy_debounce_marker',
                    'model_breaker_open_notified',
                    'model_breaker:' || NEW.catalog_entry_id::text,
                    'legacy_debounce_planted'
                );
            ELSIF NEW.outcome = 'quota_skip'
                  AND left(
                      COALESCE(NEW.failure_reason, ''),
                      length('Monthly spend ceiling reached')
                  ) = 'Monthly spend ceiling reached' THEN
                -- Here the note IS load-bearing: the retired fleet-halt helper
                -- compared it against the current window and skipped on a match.
                -- Do not change this format.
                INSERT INTO public.audit_log (actor, action, target, note)
                VALUES (
                    'runtime_attention_legacy_debounce_marker',
                    'ceiling_halt_notified',
                    'ceiling_halt',
                    to_char(clock_timestamp() AT TIME ZONE 'UTC', 'YYYY-MM')
                );
            END IF;
        END IF;
        RETURN NEW;
    END;
    $runtime_attention_plant_legacy_debounce_marker_v2$;
END;
$runtime_attention_install_legacy_debounce_marker$;

-- Single source of truth for the v2 fleet-halt producer's body.
--
-- Same convergence contract as install_legacy_debounce_marker above: the
-- body cannot live only in upgrade_producers_v2, which core_199 invokes once
-- and which never re-runs on a database already at version 2.  finalize_interface
-- adopts this definition on every init-db rerun, so a fresh bootstrap and an
-- already-upgraded database cannot drift.
--
-- CREATE OR REPLACE preserves the function's OID, owner, and ACL, so the
-- finalizer's ownership work is not undone.
CREATE OR REPLACE FUNCTION runtime_attention_admin.install_fleet_halt_producer_v2()
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $runtime_attention_install_fleet_halt_producer_v2$
BEGIN
    CREATE OR REPLACE FUNCTION public.append_runtime_attention_fleet_halt()
    RETURNS UUID
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
    AS $runtime_attention_fleet_halt_v2$
    DECLARE
        -- transaction_timestamp(), not clock_timestamp(), and identical to v1's
        -- declaration below.  bu-jxelx: v2 had drifted to clock_timestamp() while
        -- the Python recorder computed a second, independent month expression for
        -- an advisory lock it took before inserting the denial row.  Across a UTC
        -- month rollover the two disagreed, so that lock serialized a month nobody
        -- was writing, at exactly the moment the fleet-halt path is most likely to
        -- fire; the unique index on fleet_halt_month kept it from double-paging, so
        -- it degraded silently.  bu-86t7r then removed the recorder's lock as
        -- redundant with the one this body takes below, which leaves v_month the
        -- only month the transaction names -- it is what this body locks on, what
        -- it filters evidence by, and what it writes.  Keep it one declaration read
        -- by all three: that, rather than the choice of clock, is what makes the
        -- bu-jxelx class of disagreement impossible.
        v_month DATE := date_trunc('month', now() AT TIME ZONE 'UTC')::date;
        v_denied_count INTEGER;
        v_first_denied_at TIMESTAMPTZ;
        v_episode_id UUID;
        v_enabled BOOLEAN;
        v_activated_at TIMESTAMPTZ;
    BEGIN
        IF COALESCE(current_setting('role', true), '') <> ALL (ARRAY[
            'butler_chronicler_rw', 'butler_concierge_rw', 'butler_education_rw',
            'butler_finance_rw', 'butler_general_rw', 'butler_health_rw', 'butler_home_rw',
            'butler_lifestyle_rw', 'butler_messenger_rw', 'butler_qa_rw', 'butler_relationship_rw',
            'butler_switchboard_rw', 'butler_travel_rw'
        ]) THEN
            RAISE EXCEPTION 'runtime-attention producer requires an active canonical SET ROLE'
                USING ERRCODE = '42501';
        END IF;
        SELECT producers_enabled, producer_activated_at
        INTO v_enabled, v_activated_at
        FROM public.runtime_attention_producer_control
        WHERE singleton;
        IF NOT COALESCE(v_enabled, false) THEN
            RETURN NULL;
        END IF;

        SELECT count(*)::integer, min(ts)
        INTO v_denied_count, v_first_denied_at
        FROM public.model_dispatch_attempts
        WHERE outcome = 'quota_skip'
          AND left(COALESCE(failure_reason, ''), length('Monthly spend ceiling reached'))
                = 'Monthly spend ceiling reached'
          -- Lower bound only, and anchored in UTC rather than the session
          -- TimeZone a bare `ts >= v_month` would borrow.  v_month is
          -- transaction-stable while the denial row's ts is the statement
          -- clock, so a transaction that crosses the UTC rollover stamps its
          -- row in the month *after* the one it locks, filters by, and writes.
          -- An equality on both bounds did not count that row, and when it was
          -- the month's first ceiling denial the RAISE below took the attempt
          -- row down with it (bu-guxz8).  Dropping the upper bound is safe
          -- here: every ts this query can see is stamped by the same server
          -- clock as now() -- the recorder writes clock_timestamp() and the
          -- column defaults to now() -- so a visible row can only sit past the
          -- month end by this transaction's own age, and a role that could
          -- hand-date a denial into a later month could equally hand-date one
          -- into this one, so the upper bound never bounded fabrication.  The
          -- widening only adds rows above the old window, so min(ts) is
          -- unchanged and the pre-activation guard below still compares the
          -- month's *first* denial against activation.
          AND ts >= (v_month::timestamp AT TIME ZONE 'UTC');
        IF v_denied_count < 1 THEN
            RAISE EXCEPTION 'runtime-attention fleet-halt trigger lacks current-month ceiling evidence'
                USING ERRCODE = '23514';
        END IF;
        -- A month already breached before activation remains dashboard-only;
        -- later denials in that same window must not manufacture a rollout page.
        IF v_activated_at IS NULL OR v_first_denied_at < v_activated_at THEN
            RETURN NULL;
        END IF;
        PERFORM pg_advisory_xact_lock(
            hashtextextended('runtime_attention_fleet_halt:' || v_month::text, 0::bigint)
        );
        INSERT INTO public.runtime_attention_outbox (
            source, fleet_halt_month, source_snapshot, payload
        )
        VALUES (
            'fleet_halt',
            v_month,
            jsonb_build_object(
                'month', v_month::text,
                'denied_count', v_denied_count,
                'first_denied_at', v_first_denied_at
            ),
            jsonb_build_object(
                'classification', 'monthly_spend_ceiling',
                'door', '/spend?openDrawer=fleet-halt'
            )
        )
        ON CONFLICT (fleet_halt_month)
            WHERE source = 'fleet_halt' AND fleet_halt_month IS NOT NULL
            DO NOTHING
        RETURNING id INTO v_episode_id;
        IF v_episode_id IS NULL THEN
            SELECT id INTO v_episode_id
            FROM public.runtime_attention_outbox
            WHERE source = 'fleet_halt' AND fleet_halt_month = v_month;
        END IF;
        RETURN v_episode_id;
    END;
    $runtime_attention_fleet_halt_v2$;
END;
$runtime_attention_install_fleet_halt_producer_v2$;

-- Re-fence the installed v4 condition interface on every init-db rerun: exact
-- owner, one owner-only RLS policy on the marker, Switchboard as the only
-- producer, and the migration login holding only the projection.
CREATE OR REPLACE FUNCTION runtime_attention_admin.finalize_condition_v4(p_migration_role NAME)
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $runtime_attention_finalize_condition_v4$
DECLARE
    v_acl_role NAME;
    v_policy_name NAME;
BEGIN
    IF to_regclass('public.runtime_attention_condition_episodes') IS NULL
       OR to_regprocedure('public.append_runtime_attention_condition(uuid)') IS NULL
       OR to_regprocedure('public.observe_runtime_attention_conditions()') IS NULL
       OR to_regclass('public.infra_conditions') IS NULL THEN
        RAISE EXCEPTION 'runtime-attention condition interface is incomplete';
    END IF;
    EXECUTE 'ALTER TABLE public.runtime_attention_condition_control OWNER TO runtime_attention_outbox_owner';
    EXECUTE 'ALTER TABLE public.runtime_attention_condition_episodes OWNER TO runtime_attention_outbox_owner';
    EXECUTE 'ALTER FUNCTION public.append_runtime_attention_condition(uuid) OWNER TO runtime_attention_outbox_owner';
    EXECUTE 'ALTER FUNCTION public.observe_runtime_attention_conditions() OWNER TO runtime_attention_outbox_owner';
    EXECUTE 'ALTER FUNCTION public.runtime_attention_upgrade_condition_v4() OWNER TO runtime_attention_outbox_owner';
    EXECUTE 'ALTER FUNCTION public.append_runtime_attention_condition(uuid) SET search_path = pg_catalog, pg_temp';
    EXECUTE 'ALTER FUNCTION public.observe_runtime_attention_conditions() SET search_path = pg_catalog, pg_temp';

    EXECUTE 'ALTER TABLE public.runtime_attention_condition_episodes ENABLE ROW LEVEL SECURITY';
    EXECUTE 'ALTER TABLE public.runtime_attention_condition_episodes FORCE ROW LEVEL SECURITY';
    FOR v_policy_name IN
        SELECT policy.polname::name
        FROM pg_policy AS policy
        WHERE policy.polrelid = 'public.runtime_attention_condition_episodes'::regclass
    LOOP
        EXECUTE format(
            'DROP POLICY %I ON public.runtime_attention_condition_episodes', v_policy_name
        );
    END LOOP;
    EXECUTE 'CREATE POLICY runtime_attention_condition_episodes_owner '
        || 'ON public.runtime_attention_condition_episodes '
        || 'FOR ALL TO runtime_attention_outbox_owner USING (true) WITH CHECK (true)';

    -- Only the no-login owner touches the marker and control rows directly;
    -- only Switchboard's role may append; only the migration login observes.
    FOR v_acl_role IN
        SELECT DISTINCT role_row.rolname::name
        FROM pg_class AS relation
        CROSS JOIN LATERAL aclexplode(
            COALESCE(relation.relacl, acldefault('r', relation.relowner))
        ) AS acl
        JOIN pg_roles AS role_row ON role_row.oid = acl.grantee
        WHERE relation.oid IN (
            'public.runtime_attention_condition_control'::regclass,
            'public.runtime_attention_condition_episodes'::regclass
        )
          AND role_row.rolname <> 'runtime_attention_outbox_owner'
    LOOP
        EXECUTE format(
            'REVOKE ALL PRIVILEGES ON TABLE public.runtime_attention_condition_control FROM %I',
            v_acl_role
        );
        EXECUTE format(
            'REVOKE ALL PRIVILEGES ON TABLE public.runtime_attention_condition_episodes FROM %I',
            v_acl_role
        );
    END LOOP;
    FOR v_acl_role IN
        SELECT DISTINCT role_row.rolname::name
        FROM pg_proc AS interface_function
        CROSS JOIN LATERAL aclexplode(
            COALESCE(interface_function.proacl, acldefault('f', interface_function.proowner))
        ) AS acl
        JOIN pg_roles AS role_row ON role_row.oid = acl.grantee
        WHERE interface_function.oid IN (
            'public.append_runtime_attention_condition(uuid)'::regprocedure,
            'public.observe_runtime_attention_conditions()'::regprocedure,
            'public.runtime_attention_upgrade_condition_v4()'::regprocedure
        )
          AND role_row.rolname <> 'runtime_attention_outbox_owner'
    LOOP
        EXECUTE format(
            'REVOKE ALL PRIVILEGES ON FUNCTION public.append_runtime_attention_condition(uuid) FROM %I',
            v_acl_role
        );
        EXECUTE format(
            'REVOKE ALL PRIVILEGES ON FUNCTION public.observe_runtime_attention_conditions() FROM %I',
            v_acl_role
        );
        EXECUTE format(
            'REVOKE ALL PRIVILEGES ON FUNCTION public.runtime_attention_upgrade_condition_v4() FROM %I',
            v_acl_role
        );
    END LOOP;
    EXECUTE 'REVOKE ALL PRIVILEGES ON TABLE public.runtime_attention_condition_control FROM PUBLIC';
    EXECUTE 'REVOKE ALL PRIVILEGES ON TABLE public.runtime_attention_condition_episodes FROM PUBLIC';
    EXECUTE 'REVOKE ALL PRIVILEGES ON FUNCTION public.append_runtime_attention_condition(uuid) FROM PUBLIC';
    EXECUTE 'REVOKE ALL PRIVILEGES ON FUNCTION public.observe_runtime_attention_conditions() FROM PUBLIC';
    EXECUTE 'REVOKE ALL PRIVILEGES ON FUNCTION public.runtime_attention_upgrade_condition_v4() FROM PUBLIC';
    EXECUTE 'GRANT EXECUTE ON FUNCTION public.append_runtime_attention_condition(uuid) TO butler_switchboard_rw';
    EXECUTE format(
        'GRANT SELECT ON TABLE public.runtime_attention_condition_control TO %I', p_migration_role
    );
    EXECUTE format(
        'GRANT EXECUTE ON FUNCTION public.observe_runtime_attention_conditions() TO %I',
        p_migration_role
    );
    EXECUTE 'GRANT SELECT ON TABLE public.infra_conditions TO runtime_attention_outbox_owner';
END;
$runtime_attention_finalize_condition_v4$;

REVOKE ALL PRIVILEGES ON FUNCTION runtime_attention_admin.finalize_condition_v4(NAME) FROM PUBLIC;

-- Re-fence the installed v5 marker sync on every init-db rerun.  The interface
-- finalizer drops every non-internal outbox trigger first, so this restores
-- the sync trigger beside the guard, with its owner-run definer pinned and
-- executable by nobody but its owner.
CREATE OR REPLACE FUNCTION runtime_attention_admin.finalize_condition_marker_v5()
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $runtime_attention_finalize_condition_marker_v5$
DECLARE
    v_acl_role NAME;
BEGIN
    IF to_regprocedure('public.runtime_attention_sync_condition_marker()') IS NULL
       OR to_regclass('public.runtime_attention_condition_episodes') IS NULL
       OR to_regclass('public.runtime_attention_outbox') IS NULL THEN
        RAISE EXCEPTION 'runtime-attention condition marker sync is incomplete';
    END IF;
    EXECUTE 'ALTER FUNCTION public.runtime_attention_sync_condition_marker() OWNER TO runtime_attention_outbox_owner';
    EXECUTE 'ALTER FUNCTION public.runtime_attention_sync_condition_marker() SET search_path = pg_catalog, pg_temp';
    EXECUTE 'ALTER FUNCTION public.runtime_attention_upgrade_condition_marker_v5() OWNER TO runtime_attention_outbox_owner';
    FOR v_acl_role IN
        SELECT DISTINCT role_row.rolname::name
        FROM pg_proc AS interface_function
        CROSS JOIN LATERAL aclexplode(
            COALESCE(interface_function.proacl, acldefault('f', interface_function.proowner))
        ) AS acl
        JOIN pg_roles AS role_row ON role_row.oid = acl.grantee
        WHERE interface_function.oid IN (
            'public.runtime_attention_sync_condition_marker()'::regprocedure,
            'public.runtime_attention_upgrade_condition_marker_v5()'::regprocedure
        )
          AND role_row.rolname <> 'runtime_attention_outbox_owner'
    LOOP
        EXECUTE format(
            'REVOKE ALL PRIVILEGES ON FUNCTION public.runtime_attention_sync_condition_marker() FROM %I',
            v_acl_role
        );
        EXECUTE format(
            'REVOKE ALL PRIVILEGES ON FUNCTION public.runtime_attention_upgrade_condition_marker_v5() FROM %I',
            v_acl_role
        );
    END LOOP;
    EXECUTE 'REVOKE ALL PRIVILEGES ON FUNCTION public.runtime_attention_sync_condition_marker() FROM PUBLIC';
    EXECUTE 'REVOKE ALL PRIVILEGES ON FUNCTION public.runtime_attention_upgrade_condition_marker_v5() FROM PUBLIC';
    EXECUTE 'DROP TRIGGER IF EXISTS runtime_attention_condition_marker_sync_trigger '
        || 'ON public.runtime_attention_outbox';
    EXECUTE 'CREATE TRIGGER runtime_attention_condition_marker_sync_trigger '
        || 'AFTER UPDATE OF lifecycle_state ON public.runtime_attention_outbox '
        || 'FOR EACH ROW '
        || 'WHEN (NEW.source = ''control_plane_condition'' '
        || 'AND NEW.lifecycle_state IS DISTINCT FROM OLD.lifecycle_state) '
        || 'EXECUTE FUNCTION public.runtime_attention_sync_condition_marker()';
END;
$runtime_attention_finalize_condition_marker_v5$;

REVOKE ALL PRIVILEGES ON FUNCTION runtime_attention_admin.finalize_condition_marker_v5() FROM PUBLIC;

CREATE OR REPLACE FUNCTION runtime_attention_admin.finalize_interface()
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $runtime_attention_finalizer$
DECLARE
    v_migration_role NAME;
    v_bootstrap_role NAME;
    v_runtime_role NAME;
    v_acl_role NAME;
    v_policy_name NAME;
    v_trigger_name NAME;
    v_outbox_owner OID;
    v_bootstrap_owner OID;
    v_interface_version INTEGER;
BEGIN
    SELECT migration_role, bootstrap_role, interface_version
    INTO v_migration_role, v_bootstrap_role, v_interface_version
    FROM runtime_attention_admin.bootstrap_configuration
    WHERE singleton;
    SELECT oid INTO v_outbox_owner
    FROM pg_roles
    WHERE rolname = 'runtime_attention_outbox_owner';
    SELECT nspowner INTO v_bootstrap_owner
    FROM pg_namespace
    WHERE nspname = 'runtime_attention_admin';
    IF v_migration_role IS NULL OR v_bootstrap_role IS NULL OR v_outbox_owner IS NULL
       OR v_bootstrap_owner IS NULL
       OR NOT COALESCE((SELECT rolsuper FROM pg_roles WHERE rolname = v_bootstrap_role), false) THEN
        RAISE EXCEPTION 'runtime-attention bootstrap configuration is untrusted';
    END IF;
    IF to_regclass('public.runtime_attention_outbox') IS NULL
       OR to_regclass('public.runtime_attention_delivery_lease') IS NULL
       OR to_regprocedure('public.append_runtime_attention_model_breaker(bigint)') IS NULL
       OR to_regprocedure('public.append_runtime_attention_fleet_halt()') IS NULL
       OR to_regprocedure('public.runtime_attention_active_switchboard_role()') IS NULL
       OR to_regprocedure('public.runtime_attention_outbox_guard()') IS NULL
       OR to_regprocedure('public.runtime_attention_delivery_lease_guard()') IS NULL
       OR to_regprocedure('public.runtime_attention_upgrade_operator_v3()') IS NULL
       OR to_regprocedure('public.runtime_attention_deactivate_operator_v3()') IS NULL
       OR to_regprocedure('public.runtime_attention_upgrade_condition_v4()') IS NULL
       OR to_regprocedure('public.runtime_attention_deactivate_condition_v4()') IS NULL
       OR to_regprocedure('public.runtime_attention_upgrade_condition_marker_v5()') IS NULL
       OR to_regprocedure('public.runtime_attention_deactivate_condition_marker_v5()') IS NULL THEN
        RAISE EXCEPTION 'runtime-attention interface is incomplete';
    END IF;
    IF EXISTS (
        SELECT 1
        FROM pg_class AS relation
        WHERE relation.oid IN (
            'public.runtime_attention_outbox'::regclass,
            'public.runtime_attention_delivery_lease'::regclass
        )
          AND relation.relowner NOT IN (v_bootstrap_owner, v_outbox_owner)
    ) OR EXISTS (
        SELECT 1
        FROM pg_proc AS interface_function
        WHERE interface_function.oid IN (
            'public.append_runtime_attention_model_breaker(bigint)'::regprocedure,
            'public.append_runtime_attention_fleet_halt()'::regprocedure,
            'public.runtime_attention_active_switchboard_role()'::regprocedure,
            'public.runtime_attention_outbox_guard()'::regprocedure,
            'public.runtime_attention_delivery_lease_guard()'::regprocedure,
            'public.runtime_attention_upgrade_operator_v3()'::regprocedure,
            'public.runtime_attention_deactivate_operator_v3()'::regprocedure,
            'public.runtime_attention_upgrade_condition_v4()'::regprocedure,
            'public.runtime_attention_deactivate_condition_v4()'::regprocedure,
            'public.runtime_attention_upgrade_condition_marker_v5()'::regprocedure,
            'public.runtime_attention_deactivate_condition_marker_v5()'::regprocedure
        )
          AND interface_function.proowner NOT IN (v_bootstrap_owner, v_outbox_owner)
    ) THEN
        RAISE EXCEPTION 'runtime-attention interface ownership is untrusted';
    END IF;

    -- The dedicated owner is deliberately a no-login, membership-free role;
    -- no shared migration/runtime login owns a SECURITY DEFINER function.
    EXECUTE 'ALTER TABLE public.runtime_attention_outbox OWNER TO runtime_attention_outbox_owner';
    EXECUTE 'ALTER TABLE public.runtime_attention_delivery_lease OWNER TO runtime_attention_outbox_owner';
    EXECUTE 'ALTER FUNCTION public.append_runtime_attention_model_breaker(bigint) OWNER TO runtime_attention_outbox_owner';
    EXECUTE 'ALTER FUNCTION public.append_runtime_attention_fleet_halt() OWNER TO runtime_attention_outbox_owner';
    EXECUTE 'ALTER FUNCTION public.runtime_attention_active_switchboard_role() OWNER TO runtime_attention_outbox_owner';
    EXECUTE 'ALTER FUNCTION public.runtime_attention_outbox_guard() OWNER TO runtime_attention_outbox_owner';
    EXECUTE 'ALTER FUNCTION public.runtime_attention_delivery_lease_guard() OWNER TO runtime_attention_outbox_owner';
    -- The v3 upgrader is bootstrap-owned until its one-shot migration has
    -- created the operator control table.  Moving it earlier would make its
    -- DDL execute with the least-privilege outbox owner.  The deactivator only
    -- updates the outbox-owned control table and can be fenced immediately.
    EXECUTE 'ALTER FUNCTION public.runtime_attention_deactivate_operator_v3() OWNER TO runtime_attention_outbox_owner';
    IF to_regclass('public.runtime_attention_operator_control') IS NOT NULL THEN
        EXECUTE 'ALTER TABLE public.runtime_attention_operator_control OWNER TO runtime_attention_outbox_owner';
        EXECUTE 'ALTER FUNCTION public.runtime_attention_upgrade_operator_v3() OWNER TO runtime_attention_outbox_owner';
    END IF;
    -- The v4 condition upgrader follows the same bootstrap-owned-until-used
    -- rule; its installed objects are re-fenced on every rerun.
    EXECUTE 'ALTER FUNCTION public.runtime_attention_deactivate_condition_v4() OWNER TO runtime_attention_outbox_owner';
    EXECUTE 'ALTER FUNCTION public.runtime_attention_deactivate_condition_marker_v5() OWNER TO runtime_attention_outbox_owner';
    IF to_regclass('public.runtime_attention_condition_control') IS NOT NULL THEN
        PERFORM runtime_attention_admin.finalize_condition_v4(v_migration_role);
    END IF;
    -- bu-mms5xl: every runtime-attention definer resolves names in pg_catalog
    -- and pg_temp only.  The migration login can CREATE in public, so a
    -- public entry would let it plant a better-matching overload (e.g.
    -- public.hashtextextended(text, integer)) that then runs as
    -- runtime_attention_outbox_owner.  Bodies schema-qualify every relation.
    -- The v3 operator functions are created once by their upgrader, so the
    -- pin on an already-upgraded database lands here.
    IF to_regprocedure('public.reissue_runtime_attention_episode(uuid)') IS NOT NULL THEN
        EXECUTE 'ALTER FUNCTION public.observe_runtime_attention_models() SET search_path = pg_catalog, pg_temp';
        EXECUTE 'ALTER FUNCTION public.observe_runtime_attention_fleet_halt() SET search_path = pg_catalog, pg_temp';
        EXECUTE 'ALTER FUNCTION public.reissue_runtime_attention_episode(uuid) SET search_path = pg_catalog, pg_temp';
    END IF;
    EXECUTE 'ALTER FUNCTION public.append_runtime_attention_model_breaker(bigint) SET search_path = pg_catalog, pg_temp';
    EXECUTE 'ALTER FUNCTION public.append_runtime_attention_fleet_halt() SET search_path = pg_catalog, pg_temp';
    EXECUTE 'ALTER FUNCTION public.runtime_attention_active_switchboard_role() SET search_path = pg_catalog, pg_temp';
    EXECUTE 'ALTER FUNCTION public.runtime_attention_outbox_guard() SET search_path = pg_catalog, pg_temp';
    EXECUTE 'ALTER FUNCTION public.runtime_attention_delivery_lease_guard() SET search_path = pg_catalog, pg_temp';

    EXECUTE 'ALTER TABLE public.runtime_attention_outbox ENABLE ROW LEVEL SECURITY';
    EXECUTE 'ALTER TABLE public.runtime_attention_outbox FORCE ROW LEVEL SECURITY';
    EXECUTE 'ALTER TABLE public.runtime_attention_delivery_lease ENABLE ROW LEVEL SECURITY';
    EXECUTE 'ALTER TABLE public.runtime_attention_delivery_lease FORCE ROW LEVEL SECURITY';

    -- RLS policies compose permissively.  Remove every non-system policy
    -- before restoring the two fixed policies so an ad-hoc broad policy
    -- cannot survive an init-db rerun beside the active-role gate.
    FOR v_policy_name IN
        SELECT policy.polname::name
        FROM pg_policy AS policy
        WHERE policy.polrelid = 'public.runtime_attention_outbox'::regclass
    LOOP
        EXECUTE format(
            'DROP POLICY %I ON public.runtime_attention_outbox', v_policy_name
        );
    END LOOP;
    EXECUTE 'CREATE POLICY runtime_attention_outbox_owner ON public.runtime_attention_outbox '
        || 'FOR ALL TO runtime_attention_outbox_owner USING (true) WITH CHECK (true)';
    EXECUTE 'CREATE POLICY runtime_attention_outbox_switchboard ON public.runtime_attention_outbox '
        || 'FOR ALL TO butler_switchboard_rw '
        || 'USING (public.runtime_attention_active_switchboard_role()) '
        || 'WITH CHECK (public.runtime_attention_active_switchboard_role())';

    FOR v_policy_name IN
        SELECT policy.polname::name
        FROM pg_policy AS policy
        WHERE policy.polrelid = 'public.runtime_attention_delivery_lease'::regclass
    LOOP
        EXECUTE format(
            'DROP POLICY %I ON public.runtime_attention_delivery_lease', v_policy_name
        );
    END LOOP;
    EXECUTE 'CREATE POLICY runtime_attention_delivery_lease_owner ON public.runtime_attention_delivery_lease '
        || 'FOR ALL TO runtime_attention_outbox_owner USING (true) WITH CHECK (true)';
    EXECUTE 'CREATE POLICY runtime_attention_delivery_lease_switchboard ON public.runtime_attention_delivery_lease '
        || 'FOR ALL TO butler_switchboard_rw '
        || 'USING (public.runtime_attention_active_switchboard_role()) '
        || 'WITH CHECK (public.runtime_attention_active_switchboard_role())';

    -- The trigger guards are as authority-bearing as the RLS policies.  Keep
    -- the relations to exactly the bootstrap-defined guards on every rerun.
    FOR v_trigger_name IN
        SELECT trigger_row.tgname::name
        FROM pg_trigger AS trigger_row
        WHERE trigger_row.tgrelid = 'public.runtime_attention_outbox'::regclass
          AND NOT trigger_row.tgisinternal
    LOOP
        EXECUTE format(
            'DROP TRIGGER %I ON public.runtime_attention_outbox', v_trigger_name
        );
    END LOOP;
    FOR v_trigger_name IN
        SELECT trigger_row.tgname::name
        FROM pg_trigger AS trigger_row
        WHERE trigger_row.tgrelid = 'public.runtime_attention_delivery_lease'::regclass
          AND NOT trigger_row.tgisinternal
    LOOP
        EXECUTE format(
            'DROP TRIGGER %I ON public.runtime_attention_delivery_lease', v_trigger_name
        );
    END LOOP;
    EXECUTE 'CREATE TRIGGER runtime_attention_outbox_guard_trigger '
        || 'BEFORE UPDATE ON public.runtime_attention_outbox '
        || 'FOR EACH ROW EXECUTE FUNCTION public.runtime_attention_outbox_guard()';
    EXECUTE 'CREATE TRIGGER runtime_attention_delivery_lease_guard_trigger '
        || 'BEFORE INSERT OR UPDATE ON public.runtime_attention_delivery_lease '
        || 'FOR EACH ROW EXECUTE FUNCTION public.runtime_attention_delivery_lease_guard()';
    -- The v5 condition-marker sync is the one other bootstrap-defined outbox
    -- trigger; restore it (and re-fence its definer) only while installed.
    IF to_regprocedure('public.runtime_attention_sync_condition_marker()') IS NOT NULL THEN
        PERFORM runtime_attention_admin.finalize_condition_marker_v5();
    END IF;

    EXECUTE 'REVOKE ALL PRIVILEGES ON SCHEMA public FROM runtime_attention_outbox_owner';
    EXECUTE 'GRANT USAGE ON SCHEMA public TO runtime_attention_outbox_owner';
    EXECUTE 'REVOKE ALL PRIVILEGES ON TABLE public.model_catalog FROM runtime_attention_outbox_owner';
    EXECUTE 'REVOKE ALL PRIVILEGES ON TABLE public.model_dispatch_attempts FROM runtime_attention_outbox_owner';
    EXECUTE 'GRANT SELECT ON TABLE public.model_catalog TO runtime_attention_outbox_owner';
    EXECUTE 'GRANT SELECT ON TABLE public.model_dispatch_attempts TO runtime_attention_outbox_owner';

    EXECUTE 'REVOKE ALL PRIVILEGES ON TABLE public.runtime_attention_outbox FROM PUBLIC';
    EXECUTE 'REVOKE ALL PRIVILEGES ON TABLE public.runtime_attention_delivery_lease FROM PUBLIC';
    EXECUTE 'REVOKE ALL PRIVILEGES ON FUNCTION public.append_runtime_attention_model_breaker(bigint) FROM PUBLIC';
    EXECUTE 'REVOKE ALL PRIVILEGES ON FUNCTION public.append_runtime_attention_fleet_halt() FROM PUBLIC';
    EXECUTE 'REVOKE ALL PRIVILEGES ON FUNCTION public.runtime_attention_active_switchboard_role() FROM PUBLIC';
    EXECUTE 'REVOKE ALL PRIVILEGES ON FUNCTION public.runtime_attention_outbox_guard() FROM PUBLIC';
    EXECUTE 'REVOKE ALL PRIVILEGES ON FUNCTION public.runtime_attention_delivery_lease_guard() FROM PUBLIC';
    EXECUTE 'REVOKE ALL PRIVILEGES ON FUNCTION public.runtime_attention_upgrade_operator_v3() FROM PUBLIC';
    EXECUTE 'REVOKE ALL PRIVILEGES ON FUNCTION public.runtime_attention_deactivate_operator_v3() FROM PUBLIC';
    EXECUTE 'REVOKE ALL PRIVILEGES ON FUNCTION public.runtime_attention_upgrade_condition_marker_v5() FROM PUBLIC';
    EXECUTE 'REVOKE ALL PRIVILEGES ON FUNCTION public.runtime_attention_deactivate_condition_marker_v5() FROM PUBLIC';
    EXECUTE 'REVOKE ALL PRIVILEGES ON SCHEMA runtime_attention_admin FROM PUBLIC';
    EXECUTE 'REVOKE ALL PRIVILEGES ON TABLE runtime_attention_admin.bootstrap_configuration FROM PUBLIC';

    -- Remove stale direct grants to unlisted roles as well as the known
    -- init-db grants below.  A later bootstrap must not preserve an ad-hoc
    -- principal merely because it was absent from the historical role list.
    FOR v_acl_role IN
        SELECT DISTINCT role_row.rolname::name
        FROM pg_proc AS interface_function
        CROSS JOIN LATERAL aclexplode(
            COALESCE(interface_function.proacl, acldefault('f', interface_function.proowner))
        ) AS acl
        JOIN pg_roles AS role_row ON role_row.oid = acl.grantee
        WHERE interface_function.oid IN (
            'public.append_runtime_attention_model_breaker(bigint)'::regprocedure,
            'public.append_runtime_attention_fleet_halt()'::regprocedure
        )
          AND acl.privilege_type = 'EXECUTE'
          AND role_row.rolname <> ALL (ARRAY[
              'runtime_attention_outbox_owner',
              'butler_chronicler_rw', 'butler_concierge_rw', 'butler_education_rw',
              'butler_finance_rw', 'butler_general_rw', 'butler_health_rw', 'butler_home_rw',
              'butler_lifestyle_rw', 'butler_messenger_rw', 'butler_qa_rw',
              'butler_relationship_rw', 'butler_switchboard_rw', 'butler_travel_rw'
          ]::name[])
    LOOP
        EXECUTE format(
            'REVOKE ALL PRIVILEGES ON FUNCTION public.append_runtime_attention_model_breaker(bigint) FROM %I',
            v_acl_role
        );
        EXECUTE format(
            'REVOKE ALL PRIVILEGES ON FUNCTION public.append_runtime_attention_fleet_halt() FROM %I',
            v_acl_role
        );
    END LOOP;
    FOR v_acl_role IN
        SELECT DISTINCT role_row.rolname::name
        FROM pg_class AS relation
        CROSS JOIN LATERAL aclexplode(
            COALESCE(relation.relacl, acldefault('r', relation.relowner))
        ) AS acl
        JOIN pg_roles AS role_row ON role_row.oid = acl.grantee
        WHERE relation.oid IN (
            'public.runtime_attention_outbox'::regclass,
            'public.runtime_attention_delivery_lease'::regclass
        )
          AND role_row.rolname <> ALL (ARRAY[
              'runtime_attention_outbox_owner', 'butler_switchboard_rw'
          ]::name[])
    LOOP
        EXECUTE format(
            'REVOKE ALL PRIVILEGES ON TABLE public.runtime_attention_outbox FROM %I', v_acl_role
        );
        EXECUTE format(
            'REVOKE ALL PRIVILEGES ON TABLE public.runtime_attention_delivery_lease FROM %I',
            v_acl_role
        );
    END LOOP;

    -- Revoke the broad init-db grants from every reachable shared identity,
    -- then grant the two intentionally disjoint interfaces back.  The SET
    -- ROLE gates in the functions/policies make inherited membership alone
    -- insufficient proof of a producer or Switchboard identity.
    FOREACH v_runtime_role IN ARRAY ARRAY[
        'butler_chronicler_rw',
        'butler_concierge_rw',
        'butler_education_rw',
        'butler_finance_rw',
        'butler_general_rw',
        'butler_health_rw',
        'butler_home_rw',
        'butler_lifestyle_rw',
        'butler_messenger_rw',
        'butler_qa_rw',
        'butler_relationship_rw',
        'butler_switchboard_rw',
        'butler_travel_rw',
        'connector_writer'
    ]::name[] LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = v_runtime_role) THEN
            EXECUTE format('REVOKE ALL PRIVILEGES ON TABLE public.runtime_attention_outbox FROM %I', v_runtime_role);
            EXECUTE format('REVOKE ALL PRIVILEGES ON TABLE public.runtime_attention_delivery_lease FROM %I', v_runtime_role);
            EXECUTE format('REVOKE ALL PRIVILEGES ON FUNCTION public.append_runtime_attention_model_breaker(bigint) FROM %I', v_runtime_role);
            EXECUTE format('REVOKE ALL PRIVILEGES ON FUNCTION public.append_runtime_attention_fleet_halt() FROM %I', v_runtime_role);
            EXECUTE format('REVOKE ALL PRIVILEGES ON FUNCTION public.runtime_attention_active_switchboard_role() FROM %I', v_runtime_role);
            EXECUTE format('REVOKE ALL PRIVILEGES ON FUNCTION public.runtime_attention_outbox_guard() FROM %I', v_runtime_role);
            EXECUTE format('REVOKE ALL PRIVILEGES ON FUNCTION public.runtime_attention_delivery_lease_guard() FROM %I', v_runtime_role);
        END IF;
    END LOOP;
    EXECUTE format('REVOKE ALL PRIVILEGES ON TABLE public.runtime_attention_outbox FROM %I', v_migration_role);
    EXECUTE format('REVOKE ALL PRIVILEGES ON TABLE public.runtime_attention_delivery_lease FROM %I', v_migration_role);
    EXECUTE format('REVOKE ALL PRIVILEGES ON FUNCTION public.append_runtime_attention_model_breaker(bigint) FROM %I', v_migration_role);
    EXECUTE format('REVOKE ALL PRIVILEGES ON FUNCTION public.append_runtime_attention_fleet_halt() FROM %I', v_migration_role);
    EXECUTE format('REVOKE ALL PRIVILEGES ON FUNCTION public.runtime_attention_active_switchboard_role() FROM %I', v_migration_role);
    EXECUTE format('REVOKE ALL PRIVILEGES ON FUNCTION public.runtime_attention_outbox_guard() FROM %I', v_migration_role);
    EXECUTE format('REVOKE ALL PRIVILEGES ON FUNCTION public.runtime_attention_delivery_lease_guard() FROM %I', v_migration_role);
    EXECUTE format('REVOKE ALL PRIVILEGES ON SCHEMA runtime_attention_admin FROM %I', v_migration_role);
    EXECUTE format('REVOKE ALL PRIVILEGES ON TABLE runtime_attention_admin.bootstrap_configuration FROM %I', v_migration_role);
    -- The migration login is handed the installer only while the boundary is
    -- wholly absent.  Once installed, it keeps no access to the admin control
    -- functions; later core-schema runs prove the finalized catalog and no-op.
    EXECUTE format('REVOKE ALL PRIVILEGES ON FUNCTION runtime_attention_admin.finalize_interface() FROM %I', v_migration_role);
    EXECUTE format('REVOKE ALL PRIVILEGES ON FUNCTION runtime_attention_admin.install_interface() FROM %I', v_migration_role);
    EXECUTE format('REVOKE ALL PRIVILEGES ON FUNCTION runtime_attention_admin.rollback_interface() FROM %I', v_migration_role);

    FOREACH v_runtime_role IN ARRAY ARRAY[
        'butler_chronicler_rw',
        'butler_concierge_rw',
        'butler_education_rw',
        'butler_finance_rw',
        'butler_general_rw',
        'butler_health_rw',
        'butler_home_rw',
        'butler_lifestyle_rw',
        'butler_messenger_rw',
        'butler_qa_rw',
        'butler_relationship_rw',
        'butler_switchboard_rw',
        'butler_travel_rw'
    ]::name[] LOOP
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = v_runtime_role) THEN
            RAISE EXCEPTION 'runtime-attention producer role % is missing', v_runtime_role;
        END IF;
        EXECUTE format(
            'GRANT EXECUTE ON FUNCTION public.append_runtime_attention_model_breaker(bigint) TO %I',
            v_runtime_role
        );
        EXECUTE format(
            'GRANT EXECUTE ON FUNCTION public.append_runtime_attention_fleet_halt() TO %I',
            v_runtime_role
        );
    END LOOP;

    -- The delivery worker is activated (roster/switchboard/modules/__init__.py
    -- constructs and schedules it at startup), so the REQ-database-security-007
    -- carve-out that kept the finite terminal-error vocabulary and the optional
    -- notification reference ungranted no longer applies: Switchboard needs
    -- write access to record a proven terminal outcome. The
    -- ck_runtime_attention_outbox_delivery_evidence CHECK constraint remains the
    -- enforcement boundary -- only the fixed non-secret
    -- (delivery_error_class, delivery_error_detail) pairs are accepted, and
    -- notification_ref stays a plain scalar UUID with no cross-schema FK.
    EXECUTE 'GRANT SELECT, UPDATE (lifecycle_state, claim_token, claim_epoch, delivery_lease_epoch, claimed_by_instance, claimed_at, claim_expires_at, next_attempt_at, delivered_at, delivery_error_class, delivery_error_detail, notification_ref) '
        || 'ON TABLE public.runtime_attention_outbox TO butler_switchboard_rw';
    EXECUTE 'GRANT SELECT, INSERT, UPDATE ON TABLE public.runtime_attention_delivery_lease TO butler_switchboard_rw';
    EXECUTE 'GRANT EXECUTE ON FUNCTION public.runtime_attention_active_switchboard_role() TO butler_switchboard_rw';

    -- Only the dedicated definer can make an immutable source snapshot; it is
    -- not a generic payload sink.  Reassert the post-finalization shape on
    -- every init-db rerun so broad legacy grants cannot survive bootstrap.
    IF EXISTS (
        SELECT 1
        FROM aclexplode(
            COALESCE(
                (SELECT relacl FROM pg_class WHERE oid = 'public.runtime_attention_outbox'::regclass),
                acldefault('r', v_outbox_owner)
            )
        ) AS acl
        WHERE acl.grantee = 0
          AND acl.privilege_type IN ('SELECT', 'INSERT', 'UPDATE', 'DELETE')
    ) THEN
        RAISE EXCEPTION 'runtime-attention outbox PUBLIC DML ACL repair failed';
    END IF;
    EXECUTE 'ALTER DEFAULT PRIVILEGES FOR ROLE runtime_attention_outbox_owner '
        || 'IN SCHEMA public REVOKE ALL ON TABLES FROM PUBLIC';
    EXECUTE 'ALTER DEFAULT PRIVILEGES FOR ROLE runtime_attention_outbox_owner '
        || 'IN SCHEMA public REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC';

    IF v_interface_version = 1 THEN
        -- core_198 installs the inert v1 boundary.  Preserve exactly one
        -- short-lived path for the immediately following core_199 migration;
        -- upgrade_producers_v2 revokes this grant before it returns.
        EXECUTE format('GRANT USAGE ON SCHEMA runtime_attention_admin TO %I', v_migration_role);
        EXECUTE format(
            'GRANT EXECUTE ON FUNCTION runtime_attention_admin.upgrade_producers_v2() TO %I',
            v_migration_role
        );
    ELSIF v_interface_version = 2 THEN
        EXECUTE 'ALTER TABLE public.runtime_attention_producer_control '
            || 'OWNER TO runtime_attention_outbox_owner';
        EXECUTE 'REVOKE ALL PRIVILEGES ON TABLE '
            || 'public.runtime_attention_producer_control FROM PUBLIC';
        FOREACH v_runtime_role IN ARRAY ARRAY[
            'butler_chronicler_rw', 'butler_concierge_rw', 'butler_education_rw',
            'butler_finance_rw', 'butler_general_rw', 'butler_health_rw', 'butler_home_rw',
            'butler_lifestyle_rw', 'butler_messenger_rw', 'butler_qa_rw', 'butler_relationship_rw',
            'butler_switchboard_rw', 'butler_travel_rw',
            'connector_writer'
        ]::name[] LOOP
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = v_runtime_role) THEN
                EXECUTE format(
                    'REVOKE ALL PRIVILEGES ON TABLE '
                    || 'public.runtime_attention_producer_control FROM %I',
                    v_runtime_role
                );
            END IF;
        END LOOP;
        EXECUTE format(
            'REVOKE ALL PRIVILEGES ON TABLE '
            || 'public.runtime_attention_producer_control FROM %I',
            v_migration_role
        );
        -- bu-kww1r renamed the marker planter.  Its body lives in
        -- upgrade_producers_v2, which does not re-run once a database is at v2,
        -- so adopt the new name here: ALTER ... RENAME preserves the OID, which
        -- is what the trigger binds to, so this is a pure rename and the marker
        -- keeps planting across it.  Without this the ALTERs below would raise
        -- "function does not exist" on every rerun of an existing v2 database.
        -- The rename alone leaves the stored body untouched; the adoption
        -- below refreshes it, which is what converges the audit literals.
        IF to_regprocedure('public.runtime_attention_plant_legacy_debounce_marker()') IS NULL
           AND to_regprocedure('public.runtime_attention_legacy_producer_fence()') IS NOT NULL
        THEN
            EXECUTE 'ALTER FUNCTION public.runtime_attention_legacy_producer_fence() '
                || 'RENAME TO runtime_attention_plant_legacy_debounce_marker';
        END IF;
        IF EXISTS (
            SELECT 1 FROM pg_trigger
            WHERE tgrelid = 'public.model_dispatch_attempts'::regclass
              AND tgname = 'runtime_attention_legacy_producer_fence_trigger'
              AND NOT tgisinternal
        ) THEN
            EXECUTE 'ALTER TRIGGER runtime_attention_legacy_producer_fence_trigger '
                || 'ON public.model_dispatch_attempts '
                || 'RENAME TO runtime_attention_plant_legacy_debounce_marker_trigger';
        END IF;
        EXECUTE 'ALTER FUNCTION public.runtime_attention_plant_legacy_debounce_marker() '
            || 'OWNER TO runtime_attention_outbox_owner';
        EXECUTE 'ALTER FUNCTION public.runtime_attention_plant_legacy_debounce_marker() '
            || 'SET search_path = pg_catalog, pg_temp';
        EXECUTE 'REVOKE ALL PRIVILEGES ON FUNCTION '
            || 'public.runtime_attention_plant_legacy_debounce_marker() FROM PUBLIC';
        -- Adopt the current body last, after the ALTERs above have proven the
        -- renamed function exists.  Doing it earlier would let a missing rename
        -- adoption create a second function under the new name while the trigger
        -- stayed bound to the old OID -- convergence that silently did nothing.
        -- CREATE OR REPLACE keeps the OID, owner, and ACL just re-asserted.
        PERFORM runtime_attention_admin.install_legacy_debounce_marker();
        -- Same adoption for the v2 fleet-halt producer: its body also lives only
        -- in the one-shot upgrader, so an existing v2 database converges on the
        -- transaction-stable month key through this rerun (bu-jxelx).  The common
        -- section above already re-asserted this function's owner and search_path,
        -- and CREATE OR REPLACE keeps both.
        PERFORM runtime_attention_admin.install_fleet_halt_producer_v2();
        EXECUTE 'GRANT INSERT ON TABLE public.audit_log TO runtime_attention_outbox_owner';
        EXECUTE 'GRANT USAGE ON SEQUENCE public.audit_log_id_seq '
            || 'TO runtime_attention_outbox_owner';
        EXECUTE format(
            'REVOKE ALL PRIVILEGES ON FUNCTION '
            || 'runtime_attention_admin.upgrade_producers_v2() FROM %I',
            v_migration_role
        );
        EXECUTE format(
            'REVOKE ALL PRIVILEGES ON SCHEMA runtime_attention_admin FROM %I',
            v_migration_role
        );
    ELSE
        RAISE EXCEPTION 'unsupported runtime-attention interface version %', v_interface_version;
    END IF;
END;
$runtime_attention_finalizer$;

CREATE OR REPLACE FUNCTION runtime_attention_admin.install_interface()
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $runtime_attention_installer$
DECLARE
    v_migration_role NAME;
    v_bootstrap_role NAME;
BEGIN
    SELECT migration_role, bootstrap_role
    INTO v_migration_role, v_bootstrap_role
    FROM runtime_attention_admin.bootstrap_configuration
    WHERE singleton;
    IF v_migration_role IS NULL OR v_bootstrap_role IS NULL THEN
        RAISE EXCEPTION 'runtime-attention bootstrap configuration is missing';
    END IF;
    IF to_regclass('public.runtime_attention_outbox') IS NOT NULL
       OR to_regclass('public.runtime_attention_delivery_lease') IS NOT NULL
       OR to_regprocedure('public.append_runtime_attention_model_breaker(bigint)') IS NOT NULL
       OR to_regprocedure('public.append_runtime_attention_fleet_halt()') IS NOT NULL
       OR to_regprocedure('public.runtime_attention_active_switchboard_role()') IS NOT NULL
       OR to_regprocedure('public.runtime_attention_outbox_guard()') IS NOT NULL
       OR to_regprocedure('public.runtime_attention_delivery_lease_guard()') IS NOT NULL THEN
        -- The core migration proves a completed final catalog before it can
        -- no-op.  The installer itself accepts only total absence, never a
        -- compatible-looking or partial boundary supplied by another owner.
        RAISE EXCEPTION 'runtime-attention interface must be absent before fixed bootstrap installation';
    END IF;
    IF to_regclass('public.model_catalog') IS NULL
       OR to_regclass('public.model_dispatch_attempts') IS NULL THEN
        RAISE EXCEPTION 'runtime-attention requires canonical model catalog and dispatch attempts';
    END IF;
    IF to_regclass('public.idx_model_dispatch_attempts_catalog_ts_id') IS NOT NULL
       OR to_regclass('public.idx_model_dispatch_attempts_outcome_ts_id') IS NOT NULL THEN
        -- These names are rollback-owned only after this installer creates
        -- them.  Never adopt an operator-created exact match that the bounded
        -- rollback would later destroy.
        RAISE EXCEPTION
            'runtime-attention reserved deterministic index already exists before installation';
    END IF;

    CREATE TABLE public.runtime_attention_outbox (
        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        source TEXT NOT NULL CHECK (source IN ('model_breaker', 'fleet_halt')),
        triggering_attempt_id BIGINT,
        fleet_halt_month DATE,
        source_snapshot JSONB NOT NULL CHECK (jsonb_typeof(source_snapshot) = 'object'),
        payload JSONB NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
        lifecycle_state TEXT NOT NULL DEFAULT 'pending'
            CHECK (lifecycle_state IN ('pending', 'sending', 'sent', 'failed', 'uncertain')),
        claim_token UUID,
        claim_epoch BIGINT NOT NULL DEFAULT 0 CHECK (claim_epoch >= 0),
        delivery_lease_epoch BIGINT,
        claimed_by_instance TEXT,
        claimed_at TIMESTAMPTZ,
        claim_expires_at TIMESTAMPTZ,
        next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        delivered_at TIMESTAMPTZ,
        -- Terminal delivery evidence: only fixed, non-secret codes can ever
        -- be persisted (ck_runtime_attention_outbox_delivery_evidence below).
        -- Producer functions never write these; only the activated
        -- Switchboard delivery worker does, via mark_failed/mark_uncertain.
        delivery_error_class TEXT,
        delivery_error_detail TEXT,
        -- Optional scalar linkage only.  Do not add a switchboard-schema FK:
        -- core-only databases must install this boundary before that schema.
        notification_ref UUID,
        retention_until TIMESTAMPTZ NOT NULL DEFAULT (now() + interval '90 days'),
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        manual_reissue_of UUID,
        CONSTRAINT ck_runtime_attention_outbox_source_edge CHECK (
            (manual_reissue_of IS NULL AND source = 'model_breaker'
                AND triggering_attempt_id IS NOT NULL AND fleet_halt_month IS NULL)
            OR (manual_reissue_of IS NULL AND source = 'fleet_halt'
                AND triggering_attempt_id IS NULL AND fleet_halt_month IS NOT NULL)
            OR (manual_reissue_of IS NOT NULL
                AND triggering_attempt_id IS NULL AND fleet_halt_month IS NULL)
        ),
        -- Safe episode fields are an explicit fixed projection.  In
        -- particular, no failure_reason, error_message, provider response, or
        -- caller-supplied free-form text can enter this durable surface.
        CONSTRAINT ck_runtime_attention_outbox_snapshot_allowlist CHECK (
            (manual_reissue_of IS NULL AND source = 'model_breaker'
                AND source_snapshot ?& ARRAY[
                    'catalog_entry_id', 'alias', 'model_id',
                    'triggering_attempt_id', 'consecutive_failures'
                ]
                AND source_snapshot - ARRAY[
                    'catalog_entry_id', 'alias', 'model_id',
                    'triggering_attempt_id', 'consecutive_failures'
                ] = '{}'::jsonb)
            OR (manual_reissue_of IS NULL AND source = 'fleet_halt'
                AND source_snapshot ?& ARRAY['month', 'denied_count', 'first_denied_at']
                AND source_snapshot - ARRAY['month', 'denied_count', 'first_denied_at']
                    = '{}'::jsonb)
            OR (manual_reissue_of IS NOT NULL
                AND source_snapshot ? 'reissue_of'
                AND source_snapshot - ARRAY['reissue_of'] = '{}'::jsonb)
        ),
        CONSTRAINT ck_runtime_attention_outbox_payload_allowlist CHECK (
            (manual_reissue_of IS NULL AND source = 'model_breaker'
                AND payload ?& ARRAY['classification', 'consecutive_failures', 'door']
                AND payload - ARRAY['classification', 'consecutive_failures', 'door'] = '{}'::jsonb)
            OR (manual_reissue_of IS NULL AND source = 'fleet_halt'
                AND payload ?& ARRAY['classification', 'door']
                AND payload - ARRAY['classification', 'door'] = '{}'::jsonb)
            OR (manual_reissue_of IS NOT NULL
                AND payload ? 'classification'
                AND payload - ARRAY['classification'] = '{}'::jsonb)
        ),
        CONSTRAINT ck_runtime_attention_outbox_retention CHECK (retention_until >= created_at),
        CONSTRAINT ck_runtime_attention_outbox_claim_shape CHECK (
            (lifecycle_state = 'pending' AND claim_token IS NULL
                AND delivery_lease_epoch IS NULL AND claimed_by_instance IS NULL
                AND claimed_at IS NULL AND claim_expires_at IS NULL)
            OR (lifecycle_state IN ('sending', 'sent', 'failed', 'uncertain')
                AND claim_token IS NOT NULL AND delivery_lease_epoch > 0
                AND claimed_by_instance IS NOT NULL AND claimed_at IS NOT NULL
                AND claim_expires_at IS NOT NULL)
        ),
        CONSTRAINT ck_runtime_attention_outbox_claim_expiry CHECK (
            claim_expires_at IS NULL
                OR (claimed_at IS NOT NULL AND claim_expires_at > claimed_at)
        ),
        CONSTRAINT ck_runtime_attention_outbox_delivery_shape CHECK (
            (lifecycle_state = 'sent' AND delivered_at IS NOT NULL)
            OR (lifecycle_state <> 'sent' AND delivered_at IS NULL)
        ),
        CONSTRAINT ck_runtime_attention_outbox_delivery_evidence CHECK (
            (
                (
                    delivery_error_class IS NULL
                    AND delivery_error_detail IS NULL
                )
                OR (
                    lifecycle_state IN ('failed', 'uncertain')
                    AND delivery_error_class IS NOT NULL
                    AND delivery_error_detail IS NOT NULL
                    AND (delivery_error_class, delivery_error_detail) IN (
                        ('pre_transport', 'recipient_unavailable'),
                        ('pre_transport', 'policy_denied'),
                        ('transport_rejected', 'provider_rejected'),
                        ('transport_uncertain', 'transport_timeout'),
                        ('transport_uncertain', 'transport_connection_lost'),
                        ('transport_uncertain', 'worker_recovery')
                    )
                )
            )
            AND (
                notification_ref IS NULL
                OR lifecycle_state IN ('sent', 'failed', 'uncertain')
            )
        )
    );
    CREATE TABLE public.runtime_attention_delivery_lease (
        lease_name TEXT PRIMARY KEY DEFAULT 'runtime_attention_delivery'
            CHECK (lease_name = 'runtime_attention_delivery'),
        lease_token UUID,
        lease_epoch BIGINT NOT NULL DEFAULT 0 CHECK (lease_epoch >= 0),
        holder_instance TEXT,
        acquired_at TIMESTAMPTZ,
        expires_at TIMESTAMPTZ,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT ck_runtime_attention_delivery_lease_shape CHECK (
            (lease_token IS NULL AND holder_instance IS NULL AND acquired_at IS NULL AND expires_at IS NULL)
            OR (lease_token IS NOT NULL AND holder_instance IS NOT NULL
                AND acquired_at IS NOT NULL AND expires_at > acquired_at)
        )
    );
    CREATE UNIQUE INDEX ux_runtime_attention_outbox_model_breaker_attempt
        ON public.runtime_attention_outbox (triggering_attempt_id)
        WHERE source = 'model_breaker' AND triggering_attempt_id IS NOT NULL;
    CREATE UNIQUE INDEX ux_runtime_attention_outbox_fleet_halt_month
        ON public.runtime_attention_outbox (fleet_halt_month)
        WHERE source = 'fleet_halt' AND fleet_halt_month IS NOT NULL;
    CREATE UNIQUE INDEX ux_runtime_attention_outbox_manual_reissue
        ON public.runtime_attention_outbox (manual_reissue_of)
        WHERE manual_reissue_of IS NOT NULL;
    CREATE INDEX idx_runtime_attention_outbox_pending_order
        ON public.runtime_attention_outbox (next_attempt_at ASC, created_at ASC, id ASC)
        WHERE lifecycle_state = 'pending';
    CREATE INDEX idx_runtime_attention_outbox_retention
        ON public.runtime_attention_outbox (retention_until ASC, id ASC);
    CREATE INDEX idx_model_dispatch_attempts_catalog_ts_id
        ON public.model_dispatch_attempts (catalog_entry_id, ts DESC, id DESC);
    CREATE INDEX idx_model_dispatch_attempts_outcome_ts_id
        ON public.model_dispatch_attempts (outcome, ts DESC, id DESC);

    CREATE FUNCTION public.runtime_attention_active_switchboard_role()
    RETURNS boolean
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
    AS $runtime_attention_switchboard_role$
    BEGIN
        IF current_setting('role', true) IS DISTINCT FROM 'butler_switchboard_rw' THEN
            RAISE EXCEPTION 'runtime-attention direct access requires SET ROLE butler_switchboard_rw'
                USING ERRCODE = '42501';
        END IF;
        RETURN true;
    END;
    $runtime_attention_switchboard_role$;

    CREATE FUNCTION public.runtime_attention_outbox_guard()
    RETURNS trigger
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
    AS $runtime_attention_guard$
    BEGIN
        IF TG_OP = 'UPDATE' THEN
            IF NEW.id IS DISTINCT FROM OLD.id
               OR NEW.source IS DISTINCT FROM OLD.source
               OR NEW.triggering_attempt_id IS DISTINCT FROM OLD.triggering_attempt_id
               OR NEW.fleet_halt_month IS DISTINCT FROM OLD.fleet_halt_month
               OR NEW.source_snapshot IS DISTINCT FROM OLD.source_snapshot
               OR NEW.payload IS DISTINCT FROM OLD.payload
               OR NEW.manual_reissue_of IS DISTINCT FROM OLD.manual_reissue_of
               OR NEW.created_at IS DISTINCT FROM OLD.created_at
               OR NEW.retention_until IS DISTINCT FROM OLD.retention_until THEN
                RAISE EXCEPTION 'runtime-attention source snapshots and retention are immutable'
                    USING ERRCODE = '23514';
            END IF;
            IF NEW.claim_epoch < OLD.claim_epoch THEN
                RAISE EXCEPTION 'runtime-attention claim epoch may not move backwards'
                    USING ERRCODE = '23514';
            END IF;

            IF OLD.lifecycle_state = 'pending' THEN
                IF NEW.lifecycle_state = 'pending' THEN
                    IF NEW.claim_epoch IS DISTINCT FROM OLD.claim_epoch THEN
                        RAISE EXCEPTION
                            'runtime-attention claim epoch may only advance with a fresh sending claim'
                            USING ERRCODE = '23514';
                    END IF;
                ELSIF NEW.lifecycle_state = 'sending' THEN
                    IF NEW.claim_token IS NULL OR NEW.delivery_lease_epoch IS NULL
                       OR NEW.delivery_lease_epoch <= 0 OR NEW.claimed_by_instance IS NULL
                       OR NEW.claimed_at IS NULL OR NEW.claim_expires_at IS NULL
                       OR NEW.claim_epoch <> OLD.claim_epoch + 1 THEN
                        RAISE EXCEPTION
                            'runtime-attention sending transition requires a fresh fenced claim'
                            USING ERRCODE = '23514';
                    END IF;
                ELSE
                    RAISE EXCEPTION
                        'runtime-attention terminal transition requires a fenced sending claim'
                        USING ERRCODE = '23514';
                END IF;
            ELSIF OLD.lifecycle_state = 'sending' THEN
                IF NEW.lifecycle_state = 'pending' THEN
                    IF NEW.claim_epoch IS DISTINCT FROM OLD.claim_epoch
                       OR NEW.claim_token IS NOT NULL
                       OR NEW.delivery_lease_epoch IS NOT NULL
                       OR NEW.claimed_by_instance IS NOT NULL
                       OR NEW.claimed_at IS NOT NULL
                       OR NEW.claim_expires_at IS NOT NULL THEN
                        RAISE EXCEPTION
                            'runtime-attention retry must clear, but not replace, its fenced claim'
                            USING ERRCODE = '23514';
                    END IF;
                ELSIF NEW.lifecycle_state IN ('sending', 'sent', 'failed', 'uncertain') THEN
                    IF NEW.claim_token IS DISTINCT FROM OLD.claim_token
                       OR NEW.claim_epoch IS DISTINCT FROM OLD.claim_epoch
                       OR NEW.delivery_lease_epoch IS DISTINCT FROM OLD.delivery_lease_epoch
                       OR NEW.claimed_by_instance IS DISTINCT FROM OLD.claimed_by_instance
                       OR NEW.claimed_at IS DISTINCT FROM OLD.claimed_at
                       OR (
                           NEW.lifecycle_state <> 'sending'
                           AND NEW.claim_expires_at IS DISTINCT FROM OLD.claim_expires_at
                       ) THEN
                        RAISE EXCEPTION
                            'runtime-attention fenced claim identity is immutable while sending'
                            USING ERRCODE = '23514';
                    END IF;
                END IF;
            ELSE
                IF NEW.lifecycle_state IS DISTINCT FROM OLD.lifecycle_state THEN
                    RAISE EXCEPTION 'runtime-attention terminal lifecycle state is immutable'
                        USING ERRCODE = '23514';
                END IF;
                IF NEW.claim_token IS DISTINCT FROM OLD.claim_token
                   OR NEW.claim_epoch IS DISTINCT FROM OLD.claim_epoch
                   OR NEW.delivery_lease_epoch IS DISTINCT FROM OLD.delivery_lease_epoch
                   OR NEW.claimed_by_instance IS DISTINCT FROM OLD.claimed_by_instance
                   OR NEW.claimed_at IS DISTINCT FROM OLD.claimed_at
                   OR NEW.claim_expires_at IS DISTINCT FROM OLD.claim_expires_at
                   OR NEW.delivered_at IS DISTINCT FROM OLD.delivered_at
                   OR NEW.delivery_error_class IS DISTINCT FROM OLD.delivery_error_class
                   OR NEW.delivery_error_detail IS DISTINCT FROM OLD.delivery_error_detail
                   OR NEW.notification_ref IS DISTINCT FROM OLD.notification_ref THEN
                    RAISE EXCEPTION 'runtime-attention terminal fence is immutable'
                        USING ERRCODE = '23514';
                END IF;
            END IF;
            NEW.updated_at := now();
        END IF;
        RETURN NEW;
    END;
    $runtime_attention_guard$;

    CREATE FUNCTION public.runtime_attention_delivery_lease_guard()
    RETURNS trigger
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
    AS $runtime_attention_lease_guard$
    BEGIN
        IF TG_OP = 'INSERT' THEN
            IF NEW.lease_token IS NULL AND NEW.lease_epoch <> 0 THEN
                RAISE EXCEPTION
                    'runtime-attention idle delivery lease must begin at epoch zero'
                    USING ERRCODE = '23514';
            ELSIF NEW.lease_token IS NOT NULL AND NEW.lease_epoch <> 1 THEN
                RAISE EXCEPTION
                    'runtime-attention lease acquisition must advance from epoch zero to one'
                    USING ERRCODE = '23514';
            END IF;
        ELSIF TG_OP = 'UPDATE' THEN
            IF NEW.lease_name IS DISTINCT FROM OLD.lease_name THEN
                RAISE EXCEPTION 'runtime-attention delivery lease name is immutable'
                    USING ERRCODE = '23514';
            END IF;
            IF NEW.lease_epoch < OLD.lease_epoch THEN
                RAISE EXCEPTION 'runtime-attention lease epoch may not move backwards'
                    USING ERRCODE = '23514';
            END IF;
            IF OLD.lease_token IS NULL THEN
                IF NEW.lease_token IS NULL AND NEW.lease_epoch <> OLD.lease_epoch THEN
                    RAISE EXCEPTION
                        'runtime-attention idle delivery lease epoch may not advance'
                        USING ERRCODE = '23514';
                ELSIF NEW.lease_token IS NOT NULL
                   AND NEW.lease_epoch <> OLD.lease_epoch + 1 THEN
                    RAISE EXCEPTION
                        'runtime-attention lease acquisition must advance exactly one epoch'
                        USING ERRCODE = '23514';
                END IF;
            ELSIF NEW.lease_token IS NULL THEN
                IF NEW.lease_epoch <> OLD.lease_epoch THEN
                    RAISE EXCEPTION
                        'runtime-attention delivery lease release must preserve its fence epoch'
                        USING ERRCODE = '23514';
                END IF;
            ELSIF NEW.lease_token IS DISTINCT FROM OLD.lease_token THEN
                IF NEW.lease_epoch <> OLD.lease_epoch + 1 THEN
                    RAISE EXCEPTION
                        'runtime-attention lease acquisition must advance exactly one epoch'
                        USING ERRCODE = '23514';
                END IF;
            ELSIF NEW.lease_epoch IS DISTINCT FROM OLD.lease_epoch
               OR NEW.holder_instance IS DISTINCT FROM OLD.holder_instance
               OR NEW.acquired_at IS DISTINCT FROM OLD.acquired_at THEN
                RAISE EXCEPTION
                    'runtime-attention active delivery lease identity is immutable'
                    USING ERRCODE = '23514';
            END IF;
            NEW.updated_at := now();
        END IF;
        RETURN NEW;
    END;
    $runtime_attention_lease_guard$;

    CREATE FUNCTION public.append_runtime_attention_model_breaker(p_triggering_attempt_id BIGINT)
    RETURNS UUID
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
    AS $runtime_attention_model_breaker$
    DECLARE
        v_catalog_entry_id UUID;
        v_alias TEXT;
        v_model_id TEXT;
        v_trigger_ts TIMESTAMPTZ;
        v_count INTEGER;
        v_all_failures BOOLEAN;
        v_latest_ts TIMESTAMPTZ;
        v_before_count INTEGER;
        v_before_all_failures BOOLEAN;
        v_before_latest_ts TIMESTAMPTZ;
        v_episode_id UUID;
    BEGIN
        IF COALESCE(current_setting('role', true), '') <> ALL (ARRAY[
            'butler_chronicler_rw', 'butler_concierge_rw', 'butler_education_rw',
            'butler_finance_rw', 'butler_general_rw', 'butler_health_rw', 'butler_home_rw',
            'butler_lifestyle_rw', 'butler_messenger_rw', 'butler_qa_rw', 'butler_relationship_rw',
            'butler_switchboard_rw', 'butler_travel_rw'
        ]) THEN
            RAISE EXCEPTION 'runtime-attention producer requires an active canonical SET ROLE'
                USING ERRCODE = '42501';
        END IF;

        SELECT attempt.catalog_entry_id, catalog.alias, catalog.model_id, attempt.ts
        INTO v_catalog_entry_id, v_alias, v_model_id, v_trigger_ts
        FROM public.model_dispatch_attempts AS attempt
        JOIN public.model_catalog AS catalog ON catalog.id = attempt.catalog_entry_id
        WHERE attempt.id = p_triggering_attempt_id
          AND attempt.outcome = 'runtime_failure';
        IF NOT FOUND THEN
            RAISE EXCEPTION 'runtime-attention model-breaker trigger must be a catalog-backed runtime failure'
                USING ERRCODE = '23514';
        END IF;
        PERFORM pg_advisory_xact_lock(hashtextextended(v_catalog_entry_id::text, 0));

        -- Derive the transition at this exact (ts, id) edge, rather than
        -- requiring it to remain the latest row at call time.  That makes
        -- concurrent half-open failures deterministic: the lowest ordered
        -- newly-open edge records once; later same-timestamp rows observe it
        -- as already open and cannot manufacture another episode.
        SELECT count(*)::integer, bool_and(outcome = 'runtime_failure'), max(ts)
        INTO v_count, v_all_failures, v_latest_ts
        FROM (
            SELECT outcome, ts
            FROM public.model_dispatch_attempts
            WHERE catalog_entry_id = v_catalog_entry_id
              AND outcome IN ('runtime_failure', 'success')
              AND (ts, id) <= (v_trigger_ts, p_triggering_attempt_id)
            ORDER BY ts DESC, id DESC
            LIMIT 5
        ) AS recent;
        IF v_count < 5 OR NOT COALESCE(v_all_failures, false)
           OR now() - v_latest_ts >= interval '15 minutes' THEN
            RAISE EXCEPTION 'runtime-attention model-breaker trigger is not an open breaker edge'
                USING ERRCODE = '23514';
        END IF;

        SELECT count(*)::integer, bool_and(outcome = 'runtime_failure'), max(ts)
        INTO v_before_count, v_before_all_failures, v_before_latest_ts
        FROM (
            SELECT outcome, ts
            FROM public.model_dispatch_attempts
            WHERE catalog_entry_id = v_catalog_entry_id
              AND outcome IN ('runtime_failure', 'success')
              AND (ts, id) < (v_trigger_ts, p_triggering_attempt_id)
            ORDER BY ts DESC, id DESC
            LIMIT 5
        ) AS preceding;
        IF v_before_count >= 5 AND COALESCE(v_before_all_failures, false)
           AND now() - v_before_latest_ts < interval '15 minutes' THEN
            RAISE EXCEPTION 'runtime-attention model-breaker edge was already open'
                USING ERRCODE = '23514';
        END IF;

        INSERT INTO public.runtime_attention_outbox (
            source, triggering_attempt_id, source_snapshot, payload
        )
        VALUES (
            'model_breaker',
            p_triggering_attempt_id,
            jsonb_build_object(
                'catalog_entry_id', v_catalog_entry_id::text,
                'alias', v_alias,
                'model_id', v_model_id,
                'triggering_attempt_id', p_triggering_attempt_id,
                'consecutive_failures', 5
            ),
            jsonb_build_object(
                'classification', 'model_breaker_open',
                'consecutive_failures', 5,
                'door', '/settings/models?highlight=' || v_catalog_entry_id::text
            )
        )
        ON CONFLICT (triggering_attempt_id)
            WHERE source = 'model_breaker' AND triggering_attempt_id IS NOT NULL
            DO NOTHING
        RETURNING id INTO v_episode_id;
        IF v_episode_id IS NULL THEN
            SELECT id INTO v_episode_id
            FROM public.runtime_attention_outbox
            WHERE source = 'model_breaker'
              AND triggering_attempt_id = p_triggering_attempt_id;
        END IF;
        RETURN v_episode_id;
    END;
    $runtime_attention_model_breaker$;

    CREATE FUNCTION public.append_runtime_attention_fleet_halt()
    RETURNS UUID
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
    AS $runtime_attention_fleet_halt$
    DECLARE
        v_month DATE := date_trunc('month', now() AT TIME ZONE 'UTC')::date;
        v_denied_count INTEGER;
        v_first_denied_at TIMESTAMPTZ;
        v_episode_id UUID;
    BEGIN
        IF COALESCE(current_setting('role', true), '') <> ALL (ARRAY[
            'butler_chronicler_rw', 'butler_concierge_rw', 'butler_education_rw',
            'butler_finance_rw', 'butler_general_rw', 'butler_health_rw', 'butler_home_rw',
            'butler_lifestyle_rw', 'butler_messenger_rw', 'butler_qa_rw', 'butler_relationship_rw',
            'butler_switchboard_rw', 'butler_travel_rw'
        ]) THEN
            RAISE EXCEPTION 'runtime-attention producer requires an active canonical SET ROLE'
                USING ERRCODE = '42501';
        END IF;
        SELECT count(*)::integer, min(ts)
        INTO v_denied_count, v_first_denied_at
        FROM public.model_dispatch_attempts
        WHERE outcome = 'quota_skip'
          AND left(COALESCE(failure_reason, ''), length('Monthly spend ceiling reached'))
                = 'Monthly spend ceiling reached'
          -- Same lower-bound-only window as the v2 body above (bu-guxz8):
          -- the month key is transaction-stable, the denial's ts is the
          -- statement clock, and a rollover-crossing denial still has to count
          -- as evidence for the month this call is guarding.
          AND ts >= (v_month::timestamp AT TIME ZONE 'UTC');
        IF v_denied_count < 1 THEN
            RAISE EXCEPTION 'runtime-attention fleet-halt trigger lacks current-month ceiling evidence'
                USING ERRCODE = '23514';
        END IF;
        PERFORM pg_advisory_xact_lock(hashtextextended('runtime_attention_fleet_halt:' || v_month::text, 0));
        INSERT INTO public.runtime_attention_outbox (
            source, fleet_halt_month, source_snapshot, payload
        )
        VALUES (
            'fleet_halt',
            v_month,
            jsonb_build_object(
                'month', v_month::text,
                'denied_count', v_denied_count,
                'first_denied_at', v_first_denied_at
            ),
            jsonb_build_object(
                'classification', 'monthly_spend_ceiling',
                'door', '/spend?outcome=quota_skip'
            )
        )
        ON CONFLICT (fleet_halt_month)
            WHERE source = 'fleet_halt' AND fleet_halt_month IS NOT NULL
            DO NOTHING
        RETURNING id INTO v_episode_id;
        IF v_episode_id IS NULL THEN
            SELECT id INTO v_episode_id
            FROM public.runtime_attention_outbox
            WHERE source = 'fleet_halt' AND fleet_halt_month = v_month;
        END IF;
        RETURN v_episode_id;
    END;
    $runtime_attention_fleet_halt$;

    PERFORM runtime_attention_admin.finalize_interface();
END;
$runtime_attention_installer$;

CREATE OR REPLACE FUNCTION runtime_attention_admin.upgrade_producers_v2()
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $runtime_attention_upgrade_v2$
DECLARE
    v_migration_role NAME;
    v_bootstrap_role NAME;
    v_interface_version INTEGER;
BEGIN
    SELECT migration_role, bootstrap_role, interface_version
    INTO v_migration_role, v_bootstrap_role, v_interface_version
    FROM runtime_attention_admin.bootstrap_configuration
    WHERE singleton;
    IF v_migration_role IS NULL OR v_bootstrap_role IS NULL
       OR v_interface_version NOT IN (1, 2) THEN
        RAISE EXCEPTION 'runtime-attention v2 upgrade requires a finalized supported interface';
    END IF;
    IF NOT COALESCE((SELECT rolsuper FROM pg_roles WHERE rolname = session_user), false)
       AND session_user <> v_migration_role THEN
        RAISE EXCEPTION 'runtime-attention v2 upgrade requires its configured migration role';
    END IF;
    IF to_regclass('public.runtime_attention_outbox') IS NULL
       OR to_regprocedure('public.append_runtime_attention_model_breaker(bigint)') IS NULL
       OR to_regprocedure('public.append_runtime_attention_fleet_halt()') IS NULL THEN
        RAISE EXCEPTION 'runtime-attention v2 upgrade requires the complete finalized v1 interface';
    END IF;
    IF v_interface_version = 1
       AND to_regclass('public.runtime_attention_producer_control') IS NOT NULL THEN
        RAISE EXCEPTION 'runtime-attention v2 reserved producer control already exists';
    END IF;

    CREATE TABLE IF NOT EXISTS public.runtime_attention_producer_control (
        singleton BOOLEAN PRIMARY KEY DEFAULT true CHECK (singleton),
        interface_version INTEGER NOT NULL CHECK (interface_version = 2),
        producers_enabled BOOLEAN NOT NULL,
        producer_activated_at TIMESTAMPTZ NOT NULL
    );
    INSERT INTO public.runtime_attention_producer_control (
        singleton, interface_version, producers_enabled, producer_activated_at
    )
    VALUES (true, 2, true, clock_timestamp())
    ON CONFLICT (singleton) DO UPDATE SET
        interface_version = 2,
        producers_enabled = true,
        producer_activated_at = EXCLUDED.producer_activated_at;

    CREATE OR REPLACE FUNCTION public.append_runtime_attention_model_breaker(
        p_triggering_attempt_id BIGINT
    )
    RETURNS UUID
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
    AS $runtime_attention_model_breaker_v2$
    DECLARE
        v_catalog_entry_id UUID;
        v_alias TEXT;
        v_model_id TEXT;
        v_trigger_ts TIMESTAMPTZ;
        v_count INTEGER;
        v_all_failures BOOLEAN;
        v_latest_ts TIMESTAMPTZ;
        v_before_count INTEGER;
        v_before_all_failures BOOLEAN;
        v_before_latest_ts TIMESTAMPTZ;
        v_episode_id UUID;
        v_enabled BOOLEAN;
    BEGIN
        IF COALESCE(current_setting('role', true), '') <> ALL (ARRAY[
            'butler_chronicler_rw', 'butler_concierge_rw', 'butler_education_rw',
            'butler_finance_rw', 'butler_general_rw', 'butler_health_rw', 'butler_home_rw',
            'butler_lifestyle_rw', 'butler_messenger_rw', 'butler_qa_rw', 'butler_relationship_rw',
            'butler_switchboard_rw', 'butler_travel_rw'
        ]) THEN
            RAISE EXCEPTION 'runtime-attention producer requires an active canonical SET ROLE'
                USING ERRCODE = '42501';
        END IF;
        SELECT producers_enabled INTO v_enabled
        FROM public.runtime_attention_producer_control
        WHERE singleton;
        IF NOT COALESCE(v_enabled, false) THEN
            RETURN NULL;
        END IF;

        SELECT attempt.catalog_entry_id, catalog.alias, catalog.model_id, attempt.ts
        INTO v_catalog_entry_id, v_alias, v_model_id, v_trigger_ts
        FROM public.model_dispatch_attempts AS attempt
        JOIN public.model_catalog AS catalog ON catalog.id = attempt.catalog_entry_id
        WHERE attempt.id = p_triggering_attempt_id
          AND attempt.outcome = 'runtime_failure';
        IF NOT FOUND THEN
            RAISE EXCEPTION 'runtime-attention model-breaker trigger must be a catalog-backed runtime failure'
                USING ERRCODE = '23514';
        END IF;
        PERFORM pg_advisory_xact_lock(hashtextextended(v_catalog_entry_id::text, 0));

        SELECT count(*)::integer, bool_and(outcome = 'runtime_failure'), max(ts)
        INTO v_count, v_all_failures, v_latest_ts
        FROM (
            SELECT outcome, ts
            FROM public.model_dispatch_attempts
            WHERE catalog_entry_id = v_catalog_entry_id
              AND outcome IN ('runtime_failure', 'success')
              AND (ts, id) <= (v_trigger_ts, p_triggering_attempt_id)
            ORDER BY ts DESC, id DESC
            LIMIT 5
        ) AS recent;
        IF v_count < 5 OR NOT COALESCE(v_all_failures, false)
           OR clock_timestamp() - v_latest_ts >= interval '15 minutes' THEN
            RAISE EXCEPTION 'runtime-attention model-breaker trigger is not an open breaker edge'
                USING ERRCODE = '23514';
        END IF;

        SELECT count(*)::integer, bool_and(outcome = 'runtime_failure'), max(ts)
        INTO v_before_count, v_before_all_failures, v_before_latest_ts
        FROM (
            SELECT outcome, ts
            FROM public.model_dispatch_attempts
            WHERE catalog_entry_id = v_catalog_entry_id
              AND outcome IN ('runtime_failure', 'success')
              AND (ts, id) < (v_trigger_ts, p_triggering_attempt_id)
            ORDER BY ts DESC, id DESC
            LIMIT 5
        ) AS preceding;
        IF v_before_count >= 5 AND COALESCE(v_before_all_failures, false)
           AND clock_timestamp() - v_before_latest_ts < interval '15 minutes' THEN
            RAISE EXCEPTION 'runtime-attention model-breaker edge was already open'
                USING ERRCODE = '23514';
        END IF;

        INSERT INTO public.runtime_attention_outbox (
            source, triggering_attempt_id, source_snapshot, payload
        )
        VALUES (
            'model_breaker',
            p_triggering_attempt_id,
            jsonb_build_object(
                'catalog_entry_id', v_catalog_entry_id::text,
                'alias', v_alias,
                'model_id', v_model_id,
                'triggering_attempt_id', p_triggering_attempt_id,
                'consecutive_failures', 5
            ),
            jsonb_build_object(
                'classification', 'model_breaker_open',
                'consecutive_failures', 5,
                'door', '/settings/models?highlight=' || v_catalog_entry_id::text
            )
        )
        ON CONFLICT (triggering_attempt_id)
            WHERE source = 'model_breaker' AND triggering_attempt_id IS NOT NULL
            DO NOTHING
        RETURNING id INTO v_episode_id;
        IF v_episode_id IS NULL THEN
            SELECT id INTO v_episode_id
            FROM public.runtime_attention_outbox
            WHERE source = 'model_breaker'
              AND triggering_attempt_id = p_triggering_attempt_id;
        END IF;
        RETURN v_episode_id;
    END;
    $runtime_attention_model_breaker_v2$;

    -- The v2 fleet-halt producer's body is defined once, in
    -- runtime_attention_admin.install_fleet_halt_producer_v2, so that this
    -- one-shot upgrader and the re-runnable finalizer cannot drift apart.
    PERFORM runtime_attention_admin.install_fleet_halt_producer_v2();

    -- The planter's body is defined once, in
    -- runtime_attention_admin.install_legacy_debounce_marker, so that this
    -- one-shot upgrader and the re-runnable finalizer cannot drift apart.
    PERFORM runtime_attention_admin.install_legacy_debounce_marker();

    DROP TRIGGER IF EXISTS runtime_attention_legacy_producer_fence_trigger
        ON public.model_dispatch_attempts;
    DROP TRIGGER IF EXISTS runtime_attention_plant_legacy_debounce_marker_trigger
        ON public.model_dispatch_attempts;
    CREATE TRIGGER runtime_attention_plant_legacy_debounce_marker_trigger
        BEFORE INSERT ON public.model_dispatch_attempts
        FOR EACH ROW
        EXECUTE FUNCTION public.runtime_attention_plant_legacy_debounce_marker();

    UPDATE runtime_attention_admin.bootstrap_configuration
    SET interface_version = 2,
        producers_enabled = true,
        producer_activated_at = clock_timestamp()
    WHERE singleton;
    PERFORM runtime_attention_admin.finalize_interface();
END;
$runtime_attention_upgrade_v2$;

CREATE OR REPLACE FUNCTION runtime_attention_admin.deactivate_producers_v2()
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $runtime_attention_deactivate_v2$
DECLARE
    v_migration_role NAME;
    v_interface_version INTEGER;
BEGIN
    IF NOT COALESCE((SELECT rolsuper FROM pg_roles WHERE rolname = session_user), false) THEN
        RAISE EXCEPTION 'core_199 downgrade requires the managed privileged bootstrap owner';
    END IF;
    SELECT migration_role, interface_version
    INTO v_migration_role, v_interface_version
    FROM runtime_attention_admin.bootstrap_configuration
    WHERE singleton;
    IF v_migration_role IS NULL OR v_interface_version <> 2 THEN
        RAISE EXCEPTION 'core_199 downgrade requires the complete v2 producer interface';
    END IF;
    UPDATE runtime_attention_admin.bootstrap_configuration
    SET producers_enabled = false
    WHERE singleton;
    UPDATE public.runtime_attention_producer_control
    SET producers_enabled = false
    WHERE singleton;
    -- Keep the legacy fence and v2 functions in place.  A later re-upgrade
    -- receives only this one-shot versioned activation path.
    EXECUTE format('GRANT USAGE ON SCHEMA runtime_attention_admin TO %I', v_migration_role);
    EXECUTE format(
        'GRANT EXECUTE ON FUNCTION runtime_attention_admin.upgrade_producers_v2() TO %I',
        v_migration_role
    );
END;
$runtime_attention_deactivate_v2$;

CREATE OR REPLACE FUNCTION runtime_attention_admin.rollback_interface()
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $runtime_attention_rollback$
DECLARE
    v_migration_role NAME;
    v_session_is_superuser BOOLEAN;
BEGIN
    SELECT rolsuper INTO v_session_is_superuser
    FROM pg_roles
    WHERE rolname = session_user;
    IF NOT COALESCE(v_session_is_superuser, false) THEN
        RAISE EXCEPTION 'core_198 downgrade requires the managed privileged bootstrap owner';
    END IF;
    SELECT migration_role INTO v_migration_role
    FROM runtime_attention_admin.bootstrap_configuration
    WHERE singleton;
    IF v_migration_role IS NULL
       OR to_regclass('public.runtime_attention_outbox') IS NULL
       OR to_regclass('public.runtime_attention_delivery_lease') IS NULL THEN
        RAISE EXCEPTION 'core_198 rollback requires the complete trusted outbox interface';
    END IF;
    -- Since core_199, `alembic downgrade` reaches this refusal only on a chain
    -- stopped at core_198: core_199's downgrade deliberately retains
    -- public.runtime_attention_producer_control and the legacy debounce-marker
    -- planter, which core_198's _TRUSTED_BOOTSTRAP_ROLLBACK_SQL preflight
    -- requires to be absent, so from head that preflight raises first and this
    -- function is never called.  A bootstrap superuser invoking
    -- rollback_interface() directly still lands here, and the migration login
    -- cannot (finalize_interface revokes its EXECUTE), so both refusals are all
    -- that stands between a hand-run rollback and a nonempty outbox.
    IF EXISTS (SELECT 1 FROM public.runtime_attention_outbox)
       OR EXISTS (SELECT 1 FROM public.runtime_attention_delivery_lease) THEN
        RAISE EXCEPTION
            'core_198 rollback refuses durable runtime-attention evidence; use forward remediation';
    END IF;
    -- The representation has no active consumer in core_198.  An empty
    -- relation is therefore the only consumer-disabled reversible state.
    LOCK TABLE public.runtime_attention_outbox, public.runtime_attention_delivery_lease IN ACCESS EXCLUSIVE MODE;
    IF EXISTS (SELECT 1 FROM public.runtime_attention_outbox)
       OR EXISTS (SELECT 1 FROM public.runtime_attention_delivery_lease) THEN
        RAISE EXCEPTION
            'core_198 rollback refuses durable runtime-attention evidence; use forward remediation';
    END IF;
    DROP TABLE public.runtime_attention_delivery_lease;
    DROP TABLE public.runtime_attention_outbox;
    DROP FUNCTION public.append_runtime_attention_model_breaker(bigint);
    DROP FUNCTION public.append_runtime_attention_fleet_halt();
    DROP FUNCTION public.runtime_attention_active_switchboard_role();
    DROP FUNCTION public.runtime_attention_outbox_guard();
    DROP FUNCTION public.runtime_attention_delivery_lease_guard();
    DROP INDEX IF EXISTS public.idx_model_dispatch_attempts_catalog_ts_id;
    DROP INDEX IF EXISTS public.idx_model_dispatch_attempts_outcome_ts_id;
    EXECUTE format('REVOKE ALL PRIVILEGES ON SCHEMA runtime_attention_admin FROM %I', v_migration_role);
    EXECUTE format('GRANT USAGE ON SCHEMA runtime_attention_admin TO %I', v_migration_role);
    EXECUTE format(
        'GRANT EXECUTE ON FUNCTION runtime_attention_admin.install_interface() TO %I',
        v_migration_role
    );
END;
$runtime_attention_rollback$;

REVOKE ALL PRIVILEGES ON FUNCTION runtime_attention_admin.finalize_interface() FROM PUBLIC;
REVOKE ALL PRIVILEGES ON FUNCTION runtime_attention_admin.install_interface() FROM PUBLIC;
REVOKE ALL PRIVILEGES ON FUNCTION runtime_attention_admin.rollback_interface() FROM PUBLIC;
REVOKE ALL PRIVILEGES ON FUNCTION runtime_attention_admin.upgrade_producers_v2() FROM PUBLIC;
REVOKE ALL PRIVILEGES ON FUNCTION runtime_attention_admin.deactivate_producers_v2() FROM PUBLIC;
REVOKE ALL PRIVILEGES ON FUNCTION runtime_attention_admin.install_legacy_debounce_marker() FROM PUBLIC;
REVOKE ALL PRIVILEGES ON FUNCTION runtime_attention_admin.install_fleet_halt_producer_v2() FROM PUBLIC;

DO $$
DECLARE
    v_migration_role NAME := COALESCE(
        NULLIF(current_setting('butlers.connecting_user', true), ''),
        'butlers'
    )::name;
BEGIN
    EXECUTE format('REVOKE ALL PRIVILEGES ON SCHEMA runtime_attention_admin FROM %I', v_migration_role);
    EXECUTE format('REVOKE ALL PRIVILEGES ON TABLE runtime_attention_admin.bootstrap_configuration FROM %I', v_migration_role);
    EXECUTE format('REVOKE ALL PRIVILEGES ON FUNCTION runtime_attention_admin.finalize_interface() FROM %I', v_migration_role);
    EXECUTE format('REVOKE ALL PRIVILEGES ON FUNCTION runtime_attention_admin.install_interface() FROM %I', v_migration_role);
    EXECUTE format('REVOKE ALL PRIVILEGES ON FUNCTION runtime_attention_admin.rollback_interface() FROM %I', v_migration_role);
    EXECUTE format('REVOKE ALL PRIVILEGES ON FUNCTION runtime_attention_admin.upgrade_producers_v2() FROM %I', v_migration_role);
    EXECUTE format('REVOKE ALL PRIVILEGES ON FUNCTION runtime_attention_admin.deactivate_producers_v2() FROM %I', v_migration_role);
    EXECUTE format('REVOKE ALL PRIVILEGES ON FUNCTION runtime_attention_admin.install_legacy_debounce_marker() FROM %I', v_migration_role);
    EXECUTE format('REVOKE ALL PRIVILEGES ON FUNCTION runtime_attention_admin.install_fleet_halt_producer_v2() FROM %I', v_migration_role);

    IF to_regclass('public.runtime_attention_outbox') IS NOT NULL
       OR to_regclass('public.runtime_attention_delivery_lease') IS NOT NULL
       OR to_regprocedure('public.append_runtime_attention_model_breaker(bigint)') IS NOT NULL
       OR to_regprocedure('public.append_runtime_attention_fleet_halt()') IS NOT NULL
       OR to_regprocedure('public.runtime_attention_active_switchboard_role()') IS NOT NULL
       OR to_regprocedure('public.runtime_attention_outbox_guard()') IS NOT NULL
       OR to_regprocedure('public.runtime_attention_delivery_lease_guard()') IS NOT NULL THEN
        PERFORM runtime_attention_admin.finalize_interface();
    ELSE
        EXECUTE format('GRANT USAGE ON SCHEMA runtime_attention_admin TO %I', v_migration_role);
        EXECUTE format(
            'GRANT EXECUTE ON FUNCTION runtime_attention_admin.install_interface() TO %I',
            v_migration_role
        );
    END IF;
END;
$$;

RESET ROLE;

-- Owner-auth migration runs as a normal migration login. Provision its isolated
-- capability role here, under bootstrap authority; never grant CREATEROLE to
-- the migrator. Login credentials/membership remain explicit host provisioning.
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'dashboard_auth_api') THEN
        CREATE ROLE dashboard_auth_api NOLOGIN NOINHERIT NOSUPERUSER NOCREATEROLE
            NOCREATEDB NOREPLICATION NOBYPASSRLS;
    END IF;
END;
$$;

-- Owner-only vendor-door writes (bu-jv1moa.40): the dashboard API takes this capability role with
-- SET LOCAL ROLE for confirm, revoke, reject and create. It is a NOLOGIN capability role like
-- dashboard_auth_api; membership for the dashboard login stays explicit host provisioning.
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'dashboard_vendor_doors') THEN
        CREATE ROLE dashboard_vendor_doors NOLOGIN NOINHERIT NOSUPERUSER NOCREATEROLE
            NOCREATEDB NOREPLICATION NOBYPASSRLS;
    END IF;
END;
$$;

-- Narrow read-only capability role for the QA handoff ConfigMap projector CronJob (bu-ejow5p.10):
-- holds SELECT on public.v_qa_handoff_packets only (granted by core_397), with no direct
-- privilege on public.qa_handoffs or any other table. Granted to the connecting user with
-- INHERIT FALSE + SET TRUE so the CronJob can assume it via SET LOCAL ROLE without inheriting
-- privileges outside that readonly transaction.
DO $$
DECLARE
    _connecting_user TEXT := COALESCE(
        NULLIF(current_setting('butlers.connecting_user', true), ''),
        'butlers'
    );
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'qa_handoff_projector') THEN
        CREATE ROLE qa_handoff_projector NOLOGIN NOINHERIT NOSUPERUSER NOCREATEROLE
            NOCREATEDB NOREPLICATION NOBYPASSRLS;
    END IF;
    EXECUTE format(
        'ALTER ROLE %I NOLOGIN NOINHERIT NOSUPERUSER NOCREATEROLE NOREPLICATION NOCREATEDB NOBYPASSRLS',
        'qa_handoff_projector'
    );
    REVOKE CREATE ON SCHEMA public FROM qa_handoff_projector;
    GRANT USAGE ON SCHEMA public TO qa_handoff_projector;
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = _connecting_user) THEN
        EXECUTE format('GRANT %I TO %I WITH INHERIT FALSE', 'qa_handoff_projector', _connecting_user);
        EXECUTE format('GRANT %I TO %I WITH SET TRUE', 'qa_handoff_projector', _connecting_user);
    END IF;
END;
$$;

-- Ordinary owner-at-creation and clause authoring are a separate purpose from
-- D13 standing-permission confirmation. Only privileged bootstrap stages DDL.
DO $attention_bootstrap$
BEGIN
 IF NOT (SELECT rolsuper FROM pg_roles WHERE rolname=current_user) THEN
  RAISE EXCEPTION 'attention bootstrap requires privileged bootstrap'; END IF;
 IF NOT EXISTS(SELECT FROM pg_roles WHERE rolname='dashboard_attention_owner') THEN
  CREATE ROLE dashboard_attention_owner NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB
   NOCREATEROLE NOREPLICATION NOBYPASSRLS;
  COMMENT ON ROLE dashboard_attention_owner IS 'butlers:dashboard-attention:core_278';
 END IF;
 IF shobj_description('dashboard_attention_owner'::regrole,'pg_authid')
  IS DISTINCT FROM 'butlers:dashboard-attention:core_278' THEN
  RAISE EXCEPTION 'untrusted attention owner role'; END IF;
 IF EXISTS(SELECT FROM pg_roles WHERE rolname='dashboard_attention_owner'
  AND (rolcanlogin OR rolinherit OR rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls))
  OR EXISTS(SELECT FROM pg_auth_members WHERE roleid='dashboard_attention_owner'::regrole
   OR member='dashboard_attention_owner'::regrole) THEN
  RAISE EXCEPTION 'attention owner role must be isolated'; END IF;
 IF EXISTS(SELECT FROM pg_namespace WHERE nspname='dashboard_attention'
  AND (nspowner<>current_user::regrole OR obj_description(oid,'pg_namespace')
   IS DISTINCT FROM 'butlers:dashboard-attention:core_278')) THEN
  RAISE EXCEPTION 'untrusted attention bootstrap namespace'; END IF;
 IF EXISTS(SELECT FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
  WHERE n.nspname='dashboard_attention'
  AND c.relname IN('bootstrap_configuration','tickets','stamps','candidate_causes','final_claims','reach_proposals','clause_decay')
  AND NOT(c.relkind='r' AND c.relowner=CASE WHEN c.oid=to_regclass('dashboard_attention.bootstrap_configuration')
   THEN current_user::regrole ELSE 'dashboard_attention_owner'::regrole END)) THEN
  RAISE EXCEPTION 'untrusted attention bootstrap table'; END IF;
 IF EXISTS(SELECT FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
  WHERE n.nspname='dashboard_attention' AND p.proname = ANY(ARRAY[
   'install_interface','finalize_interface','deactivate_interface']) AND
   (p.pronargs<>0 OR p.prorettype<>'void'::regtype OR p.proowner<>current_user::regrole
    OR NOT p.prosecdef OR p.proconfig IS DISTINCT FROM ARRAY['search_path=pg_catalog, pg_temp']::text[])) THEN
  RAISE EXCEPTION 'untrusted attention bootstrap function'; END IF;
END $attention_bootstrap$;
CREATE SCHEMA IF NOT EXISTS dashboard_attention;
COMMENT ON SCHEMA dashboard_attention IS 'butlers:dashboard-attention:core_278';
REVOKE ALL ON SCHEMA dashboard_attention FROM PUBLIC;
CREATE TABLE IF NOT EXISTS dashboard_attention.bootstrap_configuration (
 singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton),
 migration_role name NOT NULL, bootstrap_role name NOT NULL
);
INSERT INTO dashboard_attention.bootstrap_configuration VALUES(true,COALESCE(NULLIF(current_setting('butlers.connecting_user',true),''),'butlers')::name,current_user)
 ON CONFLICT(singleton) DO NOTHING;
REVOKE ALL ON dashboard_attention.bootstrap_configuration FROM PUBLIC;
DO $attention_configuration$
BEGIN
 IF NOT EXISTS(SELECT FROM dashboard_attention.bootstrap_configuration WHERE singleton
  AND migration_role=COALESCE(NULLIF(current_setting('butlers.connecting_user',true),''),'butlers')::name
  AND bootstrap_role=current_user) THEN
  RAISE EXCEPTION 'attention bootstrap configuration differs'; END IF;
END $attention_configuration$;

CREATE OR REPLACE FUNCTION dashboard_attention.finalize_interface() RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $finalize$
DECLARE n name; r name; item record; column_grant record; grantee_name text; auth_owner oid; migration_name name; owner_oid oid := 'dashboard_attention_owner'::regrole;
BEGIN
 SELECT migration_role INTO STRICT migration_name
  FROM dashboard_attention.bootstrap_configuration WHERE singleton;
 SELECT n.nspowner INTO auth_owner FROM pg_namespace n
  WHERE n.nspname='dashboard_auth'
   AND obj_description(n.oid,'pg_namespace')='butlers:dashboard-owner-auth:core_240';
 -- core240 creates this namespace under the recorded ordinary migration login.
 -- Neither a marker alone nor an arbitrary runtime-owned relation is authority.
 IF auth_owner IS NULL OR (auth_owner<>migration_name::regrole
   AND NOT (SELECT rolsuper FROM pg_roles WHERE oid=auth_owner))
  OR (SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
   WHERE n.nspname='dashboard_auth' AND c.relname IN ('instance','sessions','csrf')
    AND c.relkind='r' AND c.relowner=auth_owner)<>3 THEN
  RAISE EXCEPTION 'attention requires trusted owner authentication'; END IF;
 IF EXISTS(SELECT FROM pg_roles WHERE oid=owner_oid AND
  (rolcanlogin OR rolinherit OR rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls))
  OR EXISTS(SELECT FROM pg_auth_members WHERE roleid=owner_oid OR member=owner_oid)
  THEN RAISE EXCEPTION 'attention owner role must be isolated'; END IF;
 FOR item IN SELECT * FROM (VALUES
  ('dashboard_attention.tickets','operation,session_digest,nonce_digest,target,request_digest,credential_epoch,session_epoch,expires_at,consumed_tx,task_id,created_at'),
  ('dashboard_attention.stamps','namespace,task_id,operation,definition_digest,created_at'),
  ('dashboard_attention.candidate_causes','candidate_id,definition_digest,origin,created_at'),
  ('dashboard_attention.final_claims','namespace,task_id,original_next_run_at,definition_digest,revoked'),
  ('public.break_through_clauses','id,entity_id,sender_domain,channel,security_kind,scope,expires_at,revoked_at,created_at,created_by'),
  ('dashboard_attention.reach_proposals','id,sender_domain,channel,security_kind,scope,created_at,expires_at,consumed_at,dismissed_at,clause_id'),
  ('dashboard_attention.clause_decay','clause_id,state,changed_at')
 ) expected(relation,columns) LOOP
  IF NOT EXISTS(SELECT FROM pg_class c WHERE c.oid=to_regclass(item.relation)
   AND c.relkind='r' AND c.relowner=owner_oid
   AND (SELECT string_agg(attname,',' ORDER BY attnum) FROM pg_attribute
    WHERE attrelid=c.oid AND attnum>0 AND NOT attisdropped)=item.columns) THEN
   RAISE EXCEPTION 'untrusted attention table catalog'; END IF;
  -- Remove every pre-existing grantee, including arbitrary stale roles. Only
  -- the explicit closed grants below are restored; cache/restore is not trust.
  FOR grantee_name IN SELECT DISTINCT CASE WHEN x.grantee=0 THEN 'PUBLIC'
    ELSE quote_ident(pg_get_userbyid(x.grantee)) END
   FROM pg_class c CROSS JOIN LATERAL aclexplode(COALESCE(c.relacl,acldefault('r',c.relowner))) x
   WHERE c.oid=to_regclass(item.relation) AND x.grantee<>owner_oid LOOP
   EXECUTE format('REVOKE ALL ON TABLE %s FROM %s',item.relation,grantee_name);
  END LOOP;
  -- Table REVOKE does not revoke per-column grants. Scrub those separately,
  -- including stale arbitrary roles, before restoring the fixed read surface.
  FOR column_grant IN SELECT a.attname, CASE WHEN x.grantee=0 THEN 'PUBLIC'
    ELSE quote_ident(pg_get_userbyid(x.grantee)) END AS grantee_name
   FROM pg_attribute a CROSS JOIN LATERAL aclexplode(a.attacl) x
   WHERE a.attrelid=to_regclass(item.relation) AND a.attnum>0
    AND NOT a.attisdropped AND x.grantee<>owner_oid LOOP
   EXECUTE format('REVOKE ALL (%I) ON TABLE %s FROM %s',
    column_grant.attname,item.relation,column_grant.grantee_name);
  END LOOP;
 END LOOP;
 FOR item IN SELECT * FROM (VALUES
  ('dashboard_attention.api(text,jsonb)','jsonb'),
  ('dashboard_attention.consume(text,text,text,text,text,text,uuid)','jsonb'),
  ('dashboard_attention.definition_digest(text,uuid)','text'),
  ('dashboard_attention.evaluate(jsonb)','jsonb'),
  ('dashboard_attention.final_claim(text,uuid,timestamp with time zone)','boolean'),
  ('dashboard_attention.remember(uuid,jsonb)','boolean'),
  ('dashboard_attention.candidate_origin(uuid)','jsonb'),
  ('dashboard_attention.owner_channel_list()','jsonb'),
  ('dashboard_attention.owner_channel_revoke(uuid)','jsonb'),
  ('dashboard_attention.owner_channel_propose(jsonb)','jsonb'),
  ('dashboard_attention.decay_clauses()','jsonb'),
  ('dashboard_attention.decay_apply(jsonb)','jsonb')
 ) expected(signature,result) LOOP
  IF NOT EXISTS(SELECT FROM pg_proc p WHERE p.oid=to_regprocedure(item.signature)
   AND p.proowner=owner_oid AND p.prosecdef AND p.prorettype=item.result::regtype
   AND p.proconfig=ARRAY['search_path=pg_catalog, pg_temp']::text[]
   AND (p.oid<>to_regprocedure('dashboard_attention.final_claim(text,uuid,timestamp with time zone)') OR p.provolatile='v')) THEN
   RAISE EXCEPTION 'untrusted attention function catalog'; END IF;
  FOR grantee_name IN SELECT DISTINCT CASE WHEN x.grantee=0 THEN 'PUBLIC'
    ELSE quote_ident(pg_get_userbyid(x.grantee)) END
   FROM pg_proc p CROSS JOIN LATERAL aclexplode(COALESCE(p.proacl,acldefault('f',p.proowner))) x
   WHERE p.oid=to_regprocedure(item.signature) AND x.grantee<>owner_oid LOOP
   EXECUTE format('REVOKE ALL ON FUNCTION %s FROM %s',item.signature,grantee_name);
  END LOOP;
 END LOOP;
 IF 15<>(SELECT count(*) FROM pg_proc WHERE pronamespace='dashboard_attention'::regnamespace) THEN
  RAISE EXCEPTION 'unexpected attention function'; END IF;
 REVOKE CREATE ON SCHEMA dashboard_attention FROM dashboard_attention_owner;
 IF to_regclass('public.insight_candidates') IS NOT NULL THEN
  -- A sibling schema may still be on an older revision that changes this
  -- shared catalogue. The core278 advisory lock alone cannot fence its DDL.
  LOCK TABLE public.insight_candidates IN ACCESS EXCLUSIVE MODE;
  GRANT USAGE ON SCHEMA public TO dashboard_attention_owner;
  GRANT SELECT ON public.insight_candidates TO dashboard_attention_owner;
 END IF;
 REVOKE ALL ON dashboard_attention.candidate_causes FROM PUBLIC,dashboard_auth_api;
 REVOKE ALL ON FUNCTION dashboard_attention.remember(uuid,jsonb),dashboard_attention.candidate_origin(uuid),dashboard_attention.decay_clauses(),dashboard_attention.decay_apply(jsonb) FROM PUBLIC,dashboard_auth_api;
 IF EXISTS(SELECT FROM pg_roles WHERE rolname='butler_switchboard_rw') THEN
  GRANT EXECUTE ON FUNCTION dashboard_attention.remember(uuid,jsonb),dashboard_attention.candidate_origin(uuid) TO butler_switchboard_rw;
  -- S4 decay: the Switchboard sweep may read live clause ids and narrow them (ask, dormant); the
  -- dashboard session alone can keep or revive one.
  GRANT EXECUTE ON FUNCTION dashboard_attention.decay_clauses(),dashboard_attention.decay_apply(jsonb) TO butler_switchboard_rw;
 END IF;
 GRANT USAGE ON SCHEMA dashboard_auth TO dashboard_attention_owner;
 GRANT SELECT ON dashboard_auth.instance,dashboard_auth.sessions TO dashboard_attention_owner;
 GRANT SELECT(session_digest,digest,expires_at) ON dashboard_auth.csrf TO dashboard_attention_owner;
 GRANT UPDATE(singleton) ON dashboard_auth.instance TO dashboard_attention_owner;
 GRANT USAGE ON SCHEMA dashboard_attention TO dashboard_auth_api;
 REVOKE ALL ON FUNCTION dashboard_attention.api(text,jsonb) FROM PUBLIC;
 GRANT EXECUTE ON FUNCTION dashboard_attention.api(text,jsonb) TO dashboard_auth_api;
 REVOKE ALL ON FUNCTION dashboard_attention.owner_channel_list(),dashboard_attention.owner_channel_revoke(uuid),dashboard_attention.owner_channel_propose(jsonb) FROM PUBLIC;
 GRANT EXECUTE ON FUNCTION dashboard_attention.owner_channel_list(),dashboard_attention.owner_channel_revoke(uuid),dashboard_attention.owner_channel_propose(jsonb) TO dashboard_auth_api;
 REVOKE ALL ON FUNCTION dashboard_attention.consume(text,text,text,text,text,text,uuid),
  dashboard_attention.definition_digest(text,uuid),dashboard_attention.final_claim(text,uuid,timestamp with time zone),dashboard_attention.evaluate(jsonb)
  FROM PUBLIC,dashboard_auth_api;
 REVOKE ALL ON dashboard_attention.tickets,dashboard_attention.stamps,dashboard_attention.final_claims,
  public.break_through_clauses FROM PUBLIC,dashboard_auth_api;
 SELECT migration_role INTO STRICT r FROM dashboard_attention.bootstrap_configuration WHERE singleton;
 FOR n IN SELECT rolname FROM pg_roles WHERE rolname=r OR rolname IN(
  'butler_chronicler_rw','butler_concierge_rw','butler_education_rw','butler_finance_rw',
  'butler_general_rw','butler_health_rw','butler_home_rw','butler_lifestyle_rw',
  'butler_messenger_rw','butler_qa_rw','butler_relationship_rw','butler_switchboard_rw',
  'butler_travel_rw','butler_calendar_rw') LOOP
  EXECUTE format('GRANT USAGE ON SCHEMA dashboard_attention TO %I',n);
  EXECUTE format('REVOKE ALL ON dashboard_attention.tickets,dashboard_attention.stamps,dashboard_attention.final_claims,public.break_through_clauses FROM %I',n);
  EXECUTE format('GRANT EXECUTE ON FUNCTION dashboard_attention.consume(text,text,text,text,text,text,uuid),dashboard_attention.final_claim(text,uuid,timestamp with time zone),dashboard_attention.evaluate(jsonb) TO %I',n);
 END LOOP;
 -- Fixed owner can inspect definitions only in canonical domain schemas.
 FOR n IN SELECT nspname FROM pg_namespace WHERE nspname IN(
  'chronicler','concierge','education','finance','general','health','home','lifestyle',
  'messenger','qa','relationship','switchboard','travel','calendar') LOOP
  EXECUTE format('GRANT USAGE ON SCHEMA %I TO dashboard_attention_owner',n);
  IF to_regclass(format('%I.scheduled_tasks',n)) IS NOT NULL THEN
   EXECUTE format('GRANT SELECT ON %I.scheduled_tasks TO dashboard_attention_owner',n);
  END IF;
 END LOOP;
 EXECUTE format('GRANT USAGE ON SCHEMA dashboard_attention TO %I',r);
 EXECUTE format('GRANT SELECT ON dashboard_attention.bootstrap_configuration,dashboard_attention.tickets,dashboard_attention.stamps,dashboard_attention.final_claims,dashboard_attention.candidate_causes,dashboard_attention.reach_proposals,dashboard_attention.clause_decay,public.break_through_clauses TO %I',r);
 EXECUTE format('GRANT EXECUTE ON FUNCTION dashboard_attention.remember(uuid,jsonb),dashboard_attention.candidate_origin(uuid) TO %I',r);
END $finalize$;
REVOKE ALL ON FUNCTION dashboard_attention.finalize_interface() FROM PUBLIC;

CREATE OR REPLACE FUNCTION dashboard_attention.install_interface() RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $install$
DECLARE auth_owner oid; migration_name name;
BEGIN
 SELECT migration_role INTO STRICT migration_name
  FROM dashboard_attention.bootstrap_configuration WHERE singleton;
 SELECT n.nspowner INTO auth_owner FROM pg_namespace n
  WHERE n.nspname='dashboard_auth'
   AND obj_description(n.oid,'pg_namespace')='butlers:dashboard-owner-auth:core_240';
 -- core240 creates this namespace under the recorded ordinary migration login.
 -- Neither a marker alone nor an arbitrary runtime-owned relation is authority.
 IF auth_owner IS NULL OR (auth_owner<>migration_name::regrole
   AND NOT (SELECT rolsuper FROM pg_roles WHERE oid=auth_owner))
  OR (SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
   WHERE n.nspname='dashboard_auth' AND c.relname IN ('instance','sessions','csrf')
    AND c.relkind='r' AND c.relowner=auth_owner)<>3 THEN
  RAISE EXCEPTION 'attention requires trusted owner authentication'; END IF;
 IF to_regclass('dashboard_attention.tickets') IS NOT NULL
  OR to_regclass('dashboard_attention.candidate_causes') IS NOT NULL
  OR to_regclass('dashboard_attention.stamps') IS NOT NULL
  OR to_regclass('dashboard_attention.final_claims') IS NOT NULL
  OR to_regclass('public.break_through_clauses') IS NOT NULL THEN
  RAISE EXCEPTION 'attention installation must start absent'; END IF;
 GRANT CREATE ON SCHEMA dashboard_attention TO dashboard_attention_owner;
 CREATE TABLE dashboard_attention.tickets (
  operation uuid PRIMARY KEY, session_digest text NOT NULL CHECK(session_digest ~ '^[0-9a-f]{64}$'),
  nonce_digest text NOT NULL CHECK(nonce_digest ~ '^[0-9a-f]{64}$'),
  target text NOT NULL, request_digest text NOT NULL CHECK(request_digest ~ '^[0-9a-f]{64}$'),
  credential_epoch bigint NOT NULL, session_epoch bigint NOT NULL,
  expires_at timestamptz NOT NULL, consumed_tx bigint, task_id uuid,
  created_at timestamptz NOT NULL DEFAULT clock_timestamp()
 );
 ALTER TABLE dashboard_attention.tickets OWNER TO dashboard_attention_owner;
 CREATE TABLE dashboard_attention.stamps (
  namespace text NOT NULL, task_id uuid NOT NULL,
  operation uuid UNIQUE NOT NULL REFERENCES dashboard_attention.tickets(operation),
  definition_digest text NOT NULL CHECK(definition_digest ~ '^[0-9a-f]{64}$'),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(), PRIMARY KEY(namespace,task_id)
 );
 ALTER TABLE dashboard_attention.stamps OWNER TO dashboard_attention_owner;
 -- Claim bookkeeping is separate from the immutable creation definition.
 CREATE TABLE dashboard_attention.final_claims (
  namespace text NOT NULL, task_id uuid NOT NULL,
  original_next_run_at timestamptz NOT NULL, definition_digest text NOT NULL,
  revoked boolean NOT NULL DEFAULT false,
  PRIMARY KEY(namespace,task_id,original_next_run_at),
  FOREIGN KEY(namespace,task_id) REFERENCES dashboard_attention.stamps(namespace,task_id)
 );
 ALTER TABLE dashboard_attention.final_claims OWNER TO dashboard_attention_owner;
 CREATE TABLE public.break_through_clauses (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  entity_id uuid, sender_domain text, channel text, security_kind text,
  scope text NOT NULL CHECK(scope IN('always','quiet_hours_only')),
  expires_at timestamptz, revoked_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  created_by text NOT NULL DEFAULT 'owner' CHECK(created_by='owner'),
  CHECK(num_nonnulls(entity_id,sender_domain,channel,security_kind)>0),
  CHECK(sender_domain IS NULL OR (sender_domain=lower(sender_domain)
   AND length(sender_domain)<=253 AND sender_domain ~ '^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*$')),
  CHECK(channel IS NULL OR channel IN('telegram','email','whatsapp','dashboard')),
  CHECK(security_kind IS NULL OR security_kind IN('new_sign_in','password_changed','mfa_changed','recovery_changed','deletion_scheduled'))
 );
 ALTER TABLE public.break_through_clauses OWNER TO dashboard_attention_owner;

 CREATE TABLE dashboard_attention.candidate_causes (
  candidate_id uuid PRIMARY KEY, definition_digest text NOT NULL,
  origin jsonb NOT NULL CHECK(jsonb_typeof(origin)='object'),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp()
 );
 ALTER TABLE dashboard_attention.candidate_causes OWNER TO dashboard_attention_owner;
 CREATE FUNCTION dashboard_attention.remember(candidate uuid,p jsonb) RETURNS boolean
 LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $remember$
 DECLARE d text; caller text;
 BEGIN
  caller:=COALESCE(NULLIF(current_setting('role',true),'none'),session_user);
  IF caller<>'butler_switchboard_rw' AND caller<>(SELECT migration_role::text
   FROM dashboard_attention.bootstrap_configuration WHERE singleton) THEN RETURN false; END IF;
  IF jsonb_typeof(p)<>'object' OR octet_length(p::text)>2048
   OR EXISTS(SELECT FROM jsonb_each(p) e WHERE e.key NOT IN('namespace','task_id',
    'original_next_run_at','entity_id','sender_domain','channel','security_kind') OR jsonb_typeof(e.value)<>'string')
   THEN RETURN false; END IF;
  SELECT encode(sha256(convert_to((to_jsonb(c)-ARRAY['status','delivered_at','delivery_attempt_count','metadata','delivery_ref','lane','deliver_after','claim_id','claimed_at','attempt_started_at'])::text,'UTF8')),'hex')
   INTO d FROM public.insight_candidates c WHERE id=candidate;
  IF d IS NULL THEN RETURN false; END IF;
  INSERT INTO dashboard_attention.candidate_causes VALUES(candidate,d,p,clock_timestamp())
   ON CONFLICT(candidate_id) DO NOTHING;
  RETURN true;
 END $remember$;
 ALTER FUNCTION dashboard_attention.remember(uuid,jsonb) OWNER TO dashboard_attention_owner;
 CREATE FUNCTION dashboard_attention.candidate_origin(candidate uuid) RETURNS jsonb
 LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $candidate$
 DECLARE d text; b dashboard_attention.candidate_causes%ROWTYPE;
 BEGIN
  SELECT * INTO b FROM dashboard_attention.candidate_causes WHERE candidate_id=candidate;
  IF NOT FOUND THEN RETURN NULL; END IF;
  SELECT encode(sha256(convert_to((to_jsonb(c)-ARRAY['status','delivered_at','delivery_attempt_count','metadata','delivery_ref','lane','deliver_after','claim_id','claimed_at','attempt_started_at'])::text,'UTF8')),'hex')
   INTO d FROM public.insight_candidates c WHERE id=candidate AND status='pending';
  IF d IS DISTINCT FROM b.definition_digest THEN RETURN NULL; END IF;
  RETURN b.origin;
 END $candidate$;
 ALTER FUNCTION dashboard_attention.candidate_origin(uuid) OWNER TO dashboard_attention_owner;

 CREATE FUNCTION dashboard_attention.definition_digest(ns text,task uuid) RETURNS text
 LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $definition$
 DECLARE d text;
 BEGIN
  IF ns NOT IN('chronicler','concierge','education','finance','general','health','home','lifestyle',
   'messenger','qa','relationship','switchboard','travel','calendar') THEN RETURN NULL; END IF;
  EXECUTE format('SELECT encode(sha256(convert_to((to_jsonb(t)-ARRAY[''next_run_at'',''last_run_at'',''last_result'',''updated_at''])::text,''UTF8'')),''hex'') FROM %I.scheduled_tasks t WHERE id=$1',ns) INTO d USING task;
  RETURN d;
 END $definition$;
 ALTER FUNCTION dashboard_attention.definition_digest(text,uuid) OWNER TO dashboard_attention_owner;

 CREATE FUNCTION dashboard_attention.final_claim(ns text,task uuid,occurrence timestamptz)
 RETURNS boolean LANGUAGE plpgsql VOLATILE SECURITY DEFINER
 SET search_path=pg_catalog,pg_temp AS $final_claim$
 DECLARE caller text; definition jsonb; original_digest text; current_digest text;
 BEGIN
  caller:=COALESCE(NULLIF(current_setting('role',true),'none'),session_user);
  IF ns NOT IN('chronicler','concierge','education','finance','general','health','home','lifestyle',
   'messenger','qa','relationship','switchboard','travel','calendar') OR ns IS NULL
   OR (caller<>('butler_'||ns||'_rw') AND caller<>(SELECT migration_role::text
    FROM dashboard_attention.bootstrap_configuration WHERE singleton)) THEN RETURN false; END IF;
  IF occurrence IS NULL THEN
   -- Explicit edits/disable revoke even a cached final occurrence. Repeating
   -- disable after scheduler auto-disable is still an explicit revocation.
   UPDATE dashboard_attention.final_claims SET revoked=true WHERE namespace=ns AND task_id=task;
   RETURN true;
  END IF;
  -- VOLATILE queries see the actual same-statement RETURNING update. Require
  -- this transaction's row, a real final until_at transition and current stamp;
  -- never trust an origin flag or caller-supplied definition/digest.
  EXECUTE format('SELECT to_jsonb(t) FROM %I.scheduled_tasks t WHERE id=$1 AND NOT enabled AND next_run_at IS NULL AND until_at >= $2 AND xmin::text::numeric=mod(pg_current_xact_id()::text::numeric,4294967296)',ns)
   INTO definition USING task,occurrence;
  IF definition IS NULL OR occurrence>clock_timestamp() THEN RETURN false; END IF;
  definition:=definition-ARRAY['next_run_at','last_run_at','last_result','updated_at'];
  original_digest:=encode(sha256(convert_to((definition||'{"enabled":true}'::jsonb)::text,'UTF8')),'hex');
  IF NOT EXISTS(SELECT FROM dashboard_attention.stamps WHERE namespace=ns AND task_id=task
   AND definition_digest=original_digest) THEN RETURN false; END IF;
  current_digest:=encode(sha256(convert_to(definition::text,'UTF8')),'hex');
  INSERT INTO dashboard_attention.final_claims VALUES(ns,task,occurrence,current_digest,false)
   ON CONFLICT(namespace,task_id,original_next_run_at) DO NOTHING;
  RETURN true;
 END $final_claim$;
 ALTER FUNCTION dashboard_attention.final_claim(text,uuid,timestamp with time zone)
  OWNER TO dashboard_attention_owner;


 CREATE FUNCTION dashboard_attention.api(action text,p jsonb) RETURNS jsonb
 LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $api$
 DECLARE s dashboard_auth.instance%ROWTYPE; se dashboard_auth.sessions%ROWTYPE;
  b dashboard_attention.tickets%ROWTYPE; t timestamptz; c uuid; pr dashboard_attention.reach_proposals%ROWTYPE;
 BEGIN
  SELECT * INTO s FROM dashboard_auth.instance WHERE singleton FOR UPDATE;
  t:=clock_timestamp();
  IF NOT FOUND OR s.state NOT IN('configured_key','keyless_enrolled')
   OR s.origin IS DISTINCT FROM p->>'origin' OR s.rp_id IS DISTINCT FROM p->>'rp_id'
   OR s.key_generation IS DISTINCT FROM p->>'key_generation' THEN RETURN '{"error":"FORBIDDEN"}'; END IF;
  SELECT * INTO se FROM dashboard_auth.sessions WHERE digest=p->>'session_digest';
  IF NOT FOUND OR se.revoked OR se.expires_at<=t OR se.credential_epoch<>s.credential_epoch
   OR se.session_epoch<>s.session_epoch
   THEN RETURN '{"error":"UNAUTHORIZED"}'; END IF;
  IF action NOT IN('clause_list','proposal_list','decay_state') AND NOT EXISTS(SELECT FROM dashboard_auth.csrf
   WHERE session_digest=se.digest AND digest=p->>'csrf_digest' AND expires_at>t)
   THEN RETURN '{"error":"FORBIDDEN"}'; END IF;
  IF action='issue' THEN
   IF p->>'target' IS NULL OR p->>'request_digest' IS NULL OR p->>'nonce_digest' IS NULL
    OR p->>'target' NOT IN('chronicler','concierge','education','finance','general','health','home','lifestyle',
    'messenger','qa','relationship','switchboard','travel','calendar')
    OR p->>'request_digest' !~ '^[0-9a-f]{64}$' OR p->>'nonce_digest' !~ '^[0-9a-f]{64}$'
    OR p->>'operation' IS NULL THEN RETURN '{"error":"INVALID_REQUEST"}'; END IF;
   SELECT * INTO b FROM dashboard_attention.tickets WHERE operation=(p->>'operation')::uuid FOR UPDATE;
   IF FOUND THEN
    IF b.session_digest<>se.digest OR b.target<>p->>'target'
     OR b.request_digest<>p->>'request_digest' OR b.credential_epoch<>s.credential_epoch
     OR b.session_epoch<>s.session_epoch THEN RETURN '{"error":"FORBIDDEN"}'; END IF;
    IF b.task_id IS NOT NULL THEN RETURN jsonb_build_object('state','completed','id',b.task_id); END IF;
    IF b.expires_at<=t OR b.consumed_tx IS NOT NULL THEN RETURN '{"error":"FORBIDDEN"}'; END IF;
    UPDATE dashboard_attention.tickets SET nonce_digest=p->>'nonce_digest' WHERE operation=b.operation;
   ELSE
    INSERT INTO dashboard_attention.tickets(operation,session_digest,nonce_digest,target,request_digest,
     credential_epoch,session_epoch,expires_at) VALUES((p->>'operation')::uuid,se.digest,p->>'nonce_digest',
     p->>'target',p->>'request_digest',s.credential_epoch,s.session_epoch,least(se.expires_at,t+interval '2 minutes'));
   END IF;
   RETURN '{"state":"issued"}';
  ELSIF action='clause_create' THEN
   INSERT INTO public.break_through_clauses(entity_id,sender_domain,channel,security_kind,scope,expires_at)
    VALUES((p->>'entity_id')::uuid,p->>'sender_domain',p->>'channel',p->>'security_kind',p->>'scope',
     (p->>'expires_at')::timestamptz) RETURNING id INTO c;
   RETURN jsonb_build_object('id',c);
  ELSIF action='clause_revoke' THEN
   UPDATE public.break_through_clauses SET revoked_at=COALESCE(revoked_at,t) WHERE id=(p->>'id')::uuid
    RETURNING id INTO c;
   IF c IS NULL THEN RETURN '{"error":"INVALID_REQUEST"}'; END IF;
   RETURN jsonb_build_object('id',c);
  ELSIF action='clause_list' THEN
   RETURN jsonb_build_object('clauses',COALESCE((SELECT jsonb_agg(jsonb_build_object('id',k.id,
    'entity_id',k.entity_id,'sender_domain',k.sender_domain,'channel',k.channel,
    'security_kind',k.security_kind,'scope',k.scope,'expires_at',k.expires_at,
    'created_at',k.created_at) ORDER BY k.created_at DESC)
    FROM (SELECT * FROM public.break_through_clauses WHERE revoked_at IS NULL
     ORDER BY created_at DESC LIMIT 200) k),'[]'::jsonb));
  ELSIF action='proposal_list' THEN
   RETURN jsonb_build_object('proposals',COALESCE((SELECT jsonb_agg(jsonb_build_object('id',k.id,
    'sender_domain',k.sender_domain,'channel',k.channel,'security_kind',k.security_kind,
    'scope',k.scope,'created_at',k.created_at,'expires_at',k.expires_at) ORDER BY k.created_at DESC)
    FROM (SELECT * FROM dashboard_attention.reach_proposals WHERE consumed_at IS NULL
     AND dismissed_at IS NULL AND expires_at>t ORDER BY created_at DESC LIMIT 50) k),'[]'::jsonb));
  ELSIF action='proposal_confirm' THEN
   SELECT * INTO pr FROM dashboard_attention.reach_proposals WHERE id=(p->>'id')::uuid FOR UPDATE;
   IF NOT FOUND OR pr.consumed_at IS NOT NULL OR pr.dismissed_at IS NOT NULL OR pr.expires_at<=t
    THEN RETURN '{"error":"INVALID_REQUEST"}'; END IF;
   INSERT INTO public.break_through_clauses(sender_domain,channel,security_kind,scope)
    VALUES(pr.sender_domain,pr.channel,pr.security_kind,pr.scope) RETURNING id INTO c;
   UPDATE dashboard_attention.reach_proposals SET consumed_at=t,clause_id=c WHERE id=pr.id;
   RETURN jsonb_build_object('id',c);
  ELSIF action='proposal_dismiss' THEN
   UPDATE dashboard_attention.reach_proposals SET dismissed_at=t WHERE id=(p->>'id')::uuid
    AND consumed_at IS NULL AND dismissed_at IS NULL RETURNING id INTO c;
   IF c IS NULL THEN RETURN '{"error":"INVALID_REQUEST"}'; END IF;
   RETURN jsonb_build_object('id',c);
  ELSIF action='decay_state' THEN
   RETURN jsonb_build_object('decay',COALESCE((SELECT jsonb_agg(jsonb_build_object('clause_id',d.clause_id,
    'state',d.state,'changed_at',d.changed_at) ORDER BY d.changed_at DESC)
    FROM dashboard_attention.clause_decay d JOIN public.break_through_clauses k ON k.id=d.clause_id
    WHERE k.revoked_at IS NULL),'[]'::jsonb));
  ELSIF action='clause_keep' THEN
   UPDATE dashboard_attention.clause_decay d SET state='kept',changed_at=t
    FROM public.break_through_clauses k WHERE k.id=d.clause_id AND k.revoked_at IS NULL
    AND d.clause_id=(p->>'id')::uuid AND d.state IN('asked','dormant') RETURNING d.clause_id INTO c;
   IF c IS NULL THEN RETURN '{"error":"INVALID_REQUEST"}'; END IF;
   RETURN jsonb_build_object('id',c);
  END IF;
  RETURN '{"error":"INVALID_REQUEST"}';
 END $api$;
 ALTER FUNCTION dashboard_attention.api(text,jsonb) OWNER TO dashboard_attention_owner;

 CREATE FUNCTION dashboard_attention.consume(phase text,raw_nonce text,session_digest text,
  operation text,target text,request_digest text,task uuid) RETURNS jsonb
 LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $consume$
 DECLARE s dashboard_auth.instance%ROWTYPE; se dashboard_auth.sessions%ROWTYPE;
  b dashboard_attention.tickets%ROWTYPE; t timestamptz; d text; caller text;
 BEGIN
  caller:=COALESCE(NULLIF(current_setting('role',true),'none'),session_user);
  IF target IS NULL THEN RETURN '{"state":"refused"}'; END IF;
  IF caller<>('butler_'||target||'_rw') AND caller<>(SELECT migration_role::text
   FROM dashboard_attention.bootstrap_configuration WHERE singleton) THEN RETURN '{"state":"refused"}'; END IF;
  IF phase IS NULL OR raw_nonce IS NULL OR target IS NULL OR operation IS NULL
   OR session_digest IS NULL OR request_digest IS NULL
   OR phase NOT IN('begin','finish') OR raw_nonce !~ '^[A-Za-z0-9_-]{43}$' THEN RETURN '{"state":"refused"}'; END IF;
  SELECT * INTO s FROM dashboard_auth.instance WHERE singleton FOR SHARE;
  t:=clock_timestamp();
  IF NOT FOUND OR s.state NOT IN('configured_key','keyless_enrolled') THEN RETURN '{"state":"refused"}'; END IF;
  SELECT * INTO se FROM dashboard_auth.sessions x WHERE x.digest=consume.session_digest;
  IF NOT FOUND OR se.revoked OR se.expires_at<=t OR se.credential_epoch<>s.credential_epoch
   OR se.session_epoch<>s.session_epoch THEN RETURN '{"state":"refused"}'; END IF;
  SELECT * INTO b FROM dashboard_attention.tickets x WHERE x.operation=consume.operation::uuid FOR UPDATE;
  t:=clock_timestamp();
  IF NOT FOUND OR b.nonce_digest<>encode(sha256(convert_to(raw_nonce,'UTF8')),'hex')
   OR b.session_digest<>se.digest OR b.target<>target OR b.request_digest<>request_digest
   OR b.credential_epoch<>s.credential_epoch OR b.session_epoch<>s.session_epoch OR se.expires_at<=t
   THEN RETURN '{"state":"refused"}'; END IF;
  IF phase='begin' AND b.task_id IS NOT NULL THEN RETURN jsonb_build_object('state','completed','id',b.task_id); END IF;
  IF b.expires_at<=t THEN RETURN '{"state":"refused"}'; END IF;
  IF phase='begin' AND b.consumed_tx IS NULL THEN
   UPDATE dashboard_attention.tickets x SET consumed_tx=txid_current() WHERE x.operation=b.operation;
   RETURN '{"state":"admitted"}';
  ELSIF phase='finish' AND b.consumed_tx=txid_current() AND b.task_id IS NULL AND task IS NOT NULL THEN
   d:=dashboard_attention.definition_digest(target,task);
   IF d IS NULL THEN RETURN '{"state":"refused"}'; END IF;
   INSERT INTO dashboard_attention.stamps VALUES(target,task,b.operation,d,t);
   UPDATE dashboard_attention.tickets x SET task_id=task WHERE x.operation=b.operation;
   RETURN jsonb_build_object('state','completed','id',task);
  END IF;
  RETURN '{"state":"refused"}';
 END $consume$;
 ALTER FUNCTION dashboard_attention.consume(text,text,text,text,text,text,uuid) OWNER TO dashboard_attention_owner;

 CREATE FUNCTION dashboard_attention.evaluate(p jsonb) RETURNS jsonb
 LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $evaluate$
 DECLARE b dashboard_attention.stamps%ROWTYPE; c uuid; t timestamptz:=clock_timestamp();
 BEGIN
  IF p->>'task_id' IS NOT NULL AND p->>'namespace' IS NOT NULL THEN
   SELECT * INTO b FROM dashboard_attention.stamps WHERE namespace=p->>'namespace' AND task_id=(p->>'task_id')::uuid;
   IF FOUND AND ((b.definition_digest=dashboard_attention.definition_digest(b.namespace,b.task_id)
    AND NOT EXISTS(SELECT FROM dashboard_attention.final_claims f WHERE f.namespace=b.namespace
     AND f.task_id=b.task_id AND f.original_next_run_at=(p->>'original_next_run_at')::timestamptz))
    OR EXISTS(SELECT FROM dashboard_attention.final_claims f
     WHERE f.namespace=b.namespace AND f.task_id=b.task_id AND NOT f.revoked
     AND f.original_next_run_at=(p->>'original_next_run_at')::timestamptz
     AND f.definition_digest=dashboard_attention.definition_digest(b.namespace,b.task_id))) THEN
    RETURN jsonb_build_object('cause','owner_creation','ref',b.operation); END IF;
  END IF;
  SELECT id INTO c FROM public.break_through_clauses WHERE revoked_at IS NULL
   AND (expires_at IS NULL OR expires_at>t)
   AND (scope='always' OR p->>'gate'='quiet_hours')
   AND (entity_id IS NULL OR entity_id=(p->>'entity_id')::uuid)
   AND (sender_domain IS NULL OR sender_domain=p->>'sender_domain')
   AND (channel IS NULL OR channel=p->>'channel')
   AND (security_kind IS NULL OR security_kind=p->>'security_kind')
   AND NOT EXISTS(SELECT FROM dashboard_attention.clause_decay d
    WHERE d.clause_id=public.break_through_clauses.id AND d.state='dormant') ORDER BY created_at,id LIMIT 1;
  IF c IS NOT NULL THEN RETURN jsonb_build_object('cause','owner_clause','ref',c); END IF;
  RETURN '{"cause":"routine"}';
 END $evaluate$;
 ALTER FUNCTION dashboard_attention.evaluate(jsonb) OWNER TO dashboard_attention_owner;
 PERFORM dashboard_attention.finalize_interface();
END $install$;
REVOKE ALL ON FUNCTION dashboard_attention.install_interface() FROM PUBLIC;
CREATE OR REPLACE FUNCTION dashboard_attention.deactivate_interface() RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $deactivate$
DECLARE n name;
BEGIN
 UPDATE dashboard_attention.final_claims SET revoked=true;
 DELETE FROM dashboard_attention.tickets WHERE task_id IS NULL;
 UPDATE public.break_through_clauses SET revoked_at=COALESCE(revoked_at,clock_timestamp());
 UPDATE dashboard_attention.reach_proposals SET dismissed_at=clock_timestamp() WHERE consumed_at IS NULL AND dismissed_at IS NULL;
 FOR n IN SELECT rolname FROM pg_roles WHERE rolname<>'dashboard_attention_owner' LOOP
  EXECUTE format('REVOKE EXECUTE ON FUNCTION dashboard_attention.api(text,jsonb),dashboard_attention.consume(text,text,text,text,text,text,uuid),dashboard_attention.final_claim(text,uuid,timestamp with time zone),dashboard_attention.evaluate(jsonb),dashboard_attention.remember(uuid,jsonb),dashboard_attention.candidate_origin(uuid),dashboard_attention.owner_channel_list(),dashboard_attention.owner_channel_revoke(uuid),dashboard_attention.owner_channel_propose(jsonb),dashboard_attention.decay_clauses(),dashboard_attention.decay_apply(jsonb) FROM %I',n);
 END LOOP;
END $deactivate$;
REVOKE ALL ON FUNCTION dashboard_attention.deactivate_interface() FROM PUBLIC;

-- bu-s11n0s.8 S4: decay narrows a clause, never widens one. ``clause_decay`` holds one row per
-- clause the sweep asked about ('asked') or put dormant ('dormant'); the owner's dashboard session
-- sets 'kept' (re-arming it). A dormant clause is skipped by ``evaluate`` but stays listed and
-- revivable. The Switchboard sweep may only read live clause ids/dates (decay_clauses) and apply
-- ask/dormant to clauses old enough (decay_apply, thresholds enforced here, not by the caller).
CREATE TABLE IF NOT EXISTS dashboard_attention.clause_decay (
 clause_id uuid PRIMARY KEY,
 state text NOT NULL CHECK(state IN('asked','dormant','kept')),
 changed_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
ALTER TABLE dashboard_attention.clause_decay OWNER TO dashboard_attention_owner;
REVOKE ALL ON TABLE dashboard_attention.clause_decay FROM PUBLIC;
CREATE OR REPLACE FUNCTION dashboard_attention.decay_clauses() RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $decay_list$
BEGIN
 RETURN jsonb_build_object('clauses',COALESCE((SELECT jsonb_agg(jsonb_build_object('id',k.id,
  'created_at',k.created_at,'state',d.state,'changed_at',d.changed_at) ORDER BY k.created_at)
  FROM (SELECT * FROM public.break_through_clauses WHERE revoked_at IS NULL
   AND (expires_at IS NULL OR expires_at>clock_timestamp()) ORDER BY created_at LIMIT 500) k
  LEFT JOIN dashboard_attention.clause_decay d ON d.clause_id=k.id),'[]'::jsonb));
END $decay_list$;
ALTER FUNCTION dashboard_attention.decay_clauses() OWNER TO dashboard_attention_owner;
CREATE OR REPLACE FUNCTION dashboard_attention.decay_apply(p jsonb) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $decay_apply$
DECLARE t timestamptz:=clock_timestamp(); ask uuid[]; dormant uuid[]; asked jsonb; slept uuid[];
BEGIN
 IF p IS NULL OR jsonb_typeof(p)<>'object'
  OR EXISTS(SELECT FROM jsonb_object_keys(p) k WHERE k NOT IN('ask','dormant'))
  OR jsonb_typeof(COALESCE(p->'ask','[]'::jsonb))<>'array'
  OR jsonb_typeof(COALESCE(p->'dormant','[]'::jsonb))<>'array'
  OR jsonb_array_length(COALESCE(p->'ask','[]'::jsonb))>200
  OR jsonb_array_length(COALESCE(p->'dormant','[]'::jsonb))>200 THEN
  RETURN '{"error":"INVALID_REQUEST"}'; END IF;
 BEGIN
  SELECT COALESCE(array_agg(x::uuid),'{}') INTO ask FROM jsonb_array_elements_text(COALESCE(p->'ask','[]'::jsonb)) x;
  SELECT COALESCE(array_agg(x::uuid),'{}') INTO dormant FROM jsonb_array_elements_text(COALESCE(p->'dormant','[]'::jsonb)) x;
 EXCEPTION WHEN invalid_text_representation THEN RETURN '{"error":"INVALID_REQUEST"}'; END;
 -- Dormant first, so a clause in both lists ends dormant and is never also asked.
 WITH w AS (INSERT INTO dashboard_attention.clause_decay AS d(clause_id,state,changed_at)
  SELECT k.id,'dormant',t FROM public.break_through_clauses k WHERE k.id=ANY(dormant)
   AND k.revoked_at IS NULL AND k.created_at<=t-interval '90 days'
  ON CONFLICT (clause_id) DO UPDATE SET state='dormant',changed_at=t
   WHERE d.state='asked' OR (d.state='kept' AND d.changed_at<=t-interval '90 days')
  RETURNING d.clause_id) SELECT COALESCE(array_agg(clause_id),'{}') INTO slept FROM w;
 WITH w AS (INSERT INTO dashboard_attention.clause_decay AS d(clause_id,state,changed_at)
  SELECT k.id,'asked',t FROM public.break_through_clauses k WHERE k.id=ANY(ask) AND NOT k.id=ANY(slept)
   AND k.revoked_at IS NULL AND (k.expires_at IS NULL OR k.expires_at>t) AND k.created_at<=t-interval '30 days'
  ON CONFLICT (clause_id) DO UPDATE SET state='asked',changed_at=t
   WHERE d.state='kept' AND d.changed_at<=t-interval '30 days'
  RETURNING d.clause_id,d.changed_at) SELECT COALESCE(jsonb_agg(jsonb_build_object('id',clause_id,'at',changed_at)),'[]'::jsonb) INTO asked FROM w;
 RETURN jsonb_build_object('asked',asked,'dormant',to_jsonb(slept));
END $decay_apply$;
ALTER FUNCTION dashboard_attention.decay_apply(jsonb) OWNER TO dashboard_attention_owner;
REVOKE ALL ON FUNCTION dashboard_attention.decay_clauses(),dashboard_attention.decay_apply(jsonb) FROM PUBLIC;

-- bu-s11n0s.8 S3c-1: the Telegram owner channel may list and revoke break-through clauses, and
-- nothing else. These two SECURITY DEFINER functions are the whole of that authority: the list
-- reads the unrevoked clauses (never message content), and the revoke only sets ``revoked_at`` on
-- one still-live clause. Neither can create a clause or touch a session; ``api()`` keeps the
-- cookie session and CSRF proof for every grant. They are created here, before the grant block
-- finalizes the catalog, so a fresh install (install_interface) and an installed database both
-- reach the same thirteen-function interface. CREATE OR REPLACE keeps owner and ACL; idempotent.
-- bu-s11n0s.8 S3c-2: the Telegram owner channel may PROPOSE a clause, never create one. A proposal
-- is matchers only (never message text), expires after 24 hours and means nothing until the
-- owner confirms it on the dashboard, where the cookie session and CSRF proof of api() create the
-- real clause. The table belongs to the owner role; the only other privilege is SELECT for the migration role (so pg_dump can back it up). It is written solely by
-- owner_channel_propose, which validates every matcher and caps pending proposals at ten.
CREATE TABLE IF NOT EXISTS dashboard_attention.reach_proposals (
 id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
 sender_domain text, channel text, security_kind text,
 scope text NOT NULL CHECK(scope IN('always','quiet_hours_only')),
 created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 expires_at timestamptz NOT NULL,
 consumed_at timestamptz, dismissed_at timestamptz, clause_id uuid,
 CHECK(num_nonnulls(sender_domain,channel,security_kind)>0),
 CHECK(sender_domain IS NULL OR (sender_domain=lower(sender_domain)
  AND length(sender_domain)<=253 AND sender_domain ~ '^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*$')),
 CHECK(channel IS NULL OR channel IN('telegram','email','whatsapp','dashboard')),
 CHECK(security_kind IS NULL OR security_kind IN('new_sign_in','password_changed','mfa_changed','recovery_changed','deletion_scheduled'))
);
ALTER TABLE dashboard_attention.reach_proposals OWNER TO dashboard_attention_owner;
REVOKE ALL ON TABLE dashboard_attention.reach_proposals FROM PUBLIC;
CREATE OR REPLACE FUNCTION dashboard_attention.owner_channel_propose(p jsonb) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $propose_owner$
DECLARE d text; ch text; kind text; sc text; pid uuid; t timestamptz:=clock_timestamp(); k text;
BEGIN
 IF p IS NULL OR jsonb_typeof(p)<>'object' THEN RETURN '{"error":"INVALID_REQUEST"}'; END IF;
 FOR k IN SELECT jsonb_object_keys(p) LOOP
  IF k NOT IN('sender_domain','channel','security_kind','scope')
   OR jsonb_typeof(p->k) NOT IN('string','null') THEN RETURN '{"error":"INVALID_REQUEST"}'; END IF;
 END LOOP;
 d:=lower(p->>'sender_domain'); ch:=p->>'channel'; kind:=p->>'security_kind';
 sc:=COALESCE(p->>'scope','quiet_hours_only');
 IF num_nonnulls(d,ch,kind)=0
  OR (d IS NOT NULL AND (length(d)>253 OR d !~ '^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*$'))
  OR (ch IS NOT NULL AND ch NOT IN('telegram','email','whatsapp','dashboard'))
  OR (kind IS NOT NULL AND kind NOT IN('new_sign_in','password_changed','mfa_changed','recovery_changed','deletion_scheduled'))
  OR sc NOT IN('always','quiet_hours_only') THEN RETURN '{"error":"INVALID_REQUEST"}'; END IF;
 -- An identical live proposal is the same proposal: repeating the command is harmless.
 SELECT id INTO pid FROM dashboard_attention.reach_proposals
  WHERE consumed_at IS NULL AND dismissed_at IS NULL AND expires_at>t AND scope=sc
   AND sender_domain IS NOT DISTINCT FROM d AND channel IS NOT DISTINCT FROM ch
   AND security_kind IS NOT DISTINCT FROM kind LIMIT 1;
 IF pid IS NOT NULL THEN RETURN jsonb_build_object('id',pid); END IF;
 IF 10<=(SELECT count(*) FROM dashboard_attention.reach_proposals
  WHERE consumed_at IS NULL AND dismissed_at IS NULL AND expires_at>t) THEN
  RETURN '{"error":"RATE_LIMITED"}'; END IF;
 INSERT INTO dashboard_attention.reach_proposals(sender_domain,channel,security_kind,scope,created_at,expires_at)
  VALUES(d,ch,kind,sc,t,t+interval '24 hours') RETURNING id INTO pid;
 RETURN jsonb_build_object('id',pid);
END $propose_owner$;
ALTER FUNCTION dashboard_attention.owner_channel_propose(jsonb) OWNER TO dashboard_attention_owner;
REVOKE ALL ON FUNCTION dashboard_attention.owner_channel_propose(jsonb) FROM PUBLIC;
CREATE OR REPLACE FUNCTION dashboard_attention.owner_channel_list() RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $list_owner$
BEGIN
 RETURN jsonb_build_object('clauses',COALESCE((SELECT jsonb_agg(jsonb_build_object('id',k.id,
  'sender_domain',k.sender_domain,'channel',k.channel,'security_kind',k.security_kind,
  'scope',k.scope,'expires_at',k.expires_at) ORDER BY k.created_at DESC)
  FROM (SELECT * FROM public.break_through_clauses WHERE revoked_at IS NULL
   ORDER BY created_at DESC LIMIT 10) k),'[]'::jsonb));
END $list_owner$;
ALTER FUNCTION dashboard_attention.owner_channel_list() OWNER TO dashboard_attention_owner;
CREATE OR REPLACE FUNCTION dashboard_attention.owner_channel_revoke(clause uuid) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $revoke_owner$
DECLARE c uuid;
BEGIN
 UPDATE public.break_through_clauses SET revoked_at=clock_timestamp()
  WHERE id=clause AND revoked_at IS NULL RETURNING id INTO c;
 IF c IS NULL THEN RETURN '{"error":"INVALID_REQUEST"}'; END IF;
 RETURN jsonb_build_object('id',c);
END $revoke_owner$;
ALTER FUNCTION dashboard_attention.owner_channel_revoke(uuid) OWNER TO dashboard_attention_owner;
REVOKE ALL ON FUNCTION dashboard_attention.owner_channel_list(),dashboard_attention.owner_channel_revoke(uuid) FROM PUBLIC;

DO $attention_grant$
DECLARE migration_name name;
BEGIN
 SELECT migration_role INTO STRICT migration_name FROM dashboard_attention.bootstrap_configuration WHERE singleton;
 EXECUTE format('GRANT USAGE ON SCHEMA dashboard_attention TO %I',migration_name);
 EXECUTE format('GRANT SELECT ON dashboard_attention.bootstrap_configuration TO %I',migration_name);
 EXECUTE format('GRANT EXECUTE ON FUNCTION dashboard_attention.install_interface(),dashboard_attention.finalize_interface(),dashboard_attention.deactivate_interface() TO %I',migration_name);
 GRANT USAGE ON SCHEMA dashboard_attention TO dashboard_attention_owner;
 GRANT SELECT ON dashboard_attention.bootstrap_configuration TO dashboard_attention_owner;
 IF to_regclass('dashboard_attention.tickets') IS NOT NULL THEN
  PERFORM dashboard_attention.finalize_interface();
 END IF;
END $attention_grant$;

-- ATTENTION_API_REFRESH_BEGIN
-- bu-s11n0s.8 S3a: dashboard_attention.api gains the read-only ``clause_list`` action (no CSRF:
-- it mutates nothing; the session checks stay). install_interface creates the function only on a
-- first install; an installed one is rewritten here in place, replacing exactly the CSRF guard and
-- the tail (body, owner, proconfig and EXECUTE grants are otherwise kept). Idempotent: a rewritten
-- body no longer carries the old text.
DO $attention_api_refresh$
DECLARE f regprocedure := to_regprocedure('dashboard_attention.api(text,jsonb)'); definition text;
 old_csrf constant text := E'  IF NOT EXISTS(SELECT FROM dashboard_auth.csrf\n   WHERE session_digest=se.digest AND digest=p->>''csrf_digest'' AND expires_at>t)\n   THEN RETURN ''{"error":"FORBIDDEN"}''; END IF;\n  IF action=''issue'' THEN';
 new_csrf constant text := E'  IF action<>''clause_list'' AND NOT EXISTS(SELECT FROM dashboard_auth.csrf\n   WHERE session_digest=se.digest AND digest=p->>''csrf_digest'' AND expires_at>t)\n   THEN RETURN ''{"error":"FORBIDDEN"}''; END IF;\n  IF action=''issue'' THEN';
 old_tail constant text := E'   RETURN jsonb_build_object(''id'',c);\n  END IF;\n  RETURN ''{"error":"INVALID_REQUEST"}'';\n END';
 new_tail constant text := E'   RETURN jsonb_build_object(''id'',c);\n  ELSIF action=''clause_list'' THEN\n   RETURN jsonb_build_object(''clauses'',COALESCE((SELECT jsonb_agg(jsonb_build_object(''id'',k.id,\n    ''entity_id'',k.entity_id,''sender_domain'',k.sender_domain,''channel'',k.channel,\n    ''security_kind'',k.security_kind,''scope'',k.scope,''expires_at'',k.expires_at,\n    ''created_at'',k.created_at) ORDER BY k.created_at DESC)\n    FROM (SELECT * FROM public.break_through_clauses WHERE revoked_at IS NULL\n     ORDER BY created_at DESC LIMIT 200) k),''[]''::jsonb));\n  END IF;\n  RETURN ''{"error":"INVALID_REQUEST"}'';\n END';
BEGIN
 IF f IS NOT NULL THEN
  definition := pg_get_functiondef(f);
  IF position(old_csrf IN definition) > 0 AND position(old_tail IN definition) > 0 THEN
   EXECUTE replace(replace(definition, old_csrf, new_csrf), old_tail, new_tail);
  END IF;
 END IF;
END $attention_api_refresh$;
-- ATTENTION_API_REFRESH_END

-- ATTENTION_PROPOSAL_REFRESH_BEGIN
-- bu-s11n0s.8 S3c-2: dashboard_attention.api gains proposal_list (read only, no CSRF like
-- clause_list), proposal_confirm and proposal_dismiss (session + CSRF as for every grant).
-- An installed api() is rewritten in place, replacing exactly the CSRF guard, the declaration
-- line and the tail. Idempotent: a rewritten body no longer carries the old text.
DO $attention_proposal_refresh$
DECLARE f regprocedure := to_regprocedure('dashboard_attention.api(text,jsonb)'); definition text;
 old_csrf constant text := E'  IF action<>''clause_list'' AND NOT EXISTS(SELECT FROM dashboard_auth.csrf';
 new_csrf constant text := E'  IF action NOT IN(''clause_list'',''proposal_list'') AND NOT EXISTS(SELECT FROM dashboard_auth.csrf';
 old_decl constant text := E'  b dashboard_attention.tickets%ROWTYPE; t timestamptz; c uuid;\n BEGIN';
 new_decl constant text := E'  b dashboard_attention.tickets%ROWTYPE; t timestamptz; c uuid; pr dashboard_attention.reach_proposals%ROWTYPE;\n BEGIN';
 old_tail constant text := E'     ORDER BY created_at DESC LIMIT 200) k),''[]''::jsonb));\n  END IF;\n  RETURN ''{"error":"INVALID_REQUEST"}'';\n END';
 new_tail constant text := E'     ORDER BY created_at DESC LIMIT 200) k),''[]''::jsonb));\n  ELSIF action=''proposal_list'' THEN\n   RETURN jsonb_build_object(''proposals'',COALESCE((SELECT jsonb_agg(jsonb_build_object(''id'',k.id,\n    ''sender_domain'',k.sender_domain,''channel'',k.channel,''security_kind'',k.security_kind,\n    ''scope'',k.scope,''created_at'',k.created_at,''expires_at'',k.expires_at) ORDER BY k.created_at DESC)\n    FROM (SELECT * FROM dashboard_attention.reach_proposals WHERE consumed_at IS NULL\n     AND dismissed_at IS NULL AND expires_at>t ORDER BY created_at DESC LIMIT 50) k),''[]''::jsonb));\n  ELSIF action=''proposal_confirm'' THEN\n   SELECT * INTO pr FROM dashboard_attention.reach_proposals WHERE id=(p->>''id'')::uuid FOR UPDATE;\n   IF NOT FOUND OR pr.consumed_at IS NOT NULL OR pr.dismissed_at IS NOT NULL OR pr.expires_at<=t\n    THEN RETURN ''{"error":"INVALID_REQUEST"}''; END IF;\n   INSERT INTO public.break_through_clauses(sender_domain,channel,security_kind,scope)\n    VALUES(pr.sender_domain,pr.channel,pr.security_kind,pr.scope) RETURNING id INTO c;\n   UPDATE dashboard_attention.reach_proposals SET consumed_at=t,clause_id=c WHERE id=pr.id;\n   RETURN jsonb_build_object(''id'',c);\n  ELSIF action=''proposal_dismiss'' THEN\n   UPDATE dashboard_attention.reach_proposals SET dismissed_at=t WHERE id=(p->>''id'')::uuid\n    AND consumed_at IS NULL AND dismissed_at IS NULL RETURNING id INTO c;\n   IF c IS NULL THEN RETURN ''{"error":"INVALID_REQUEST"}''; END IF;\n   RETURN jsonb_build_object(''id'',c);\n  END IF;\n  RETURN ''{"error":"INVALID_REQUEST"}'';\n END';
BEGIN
 IF f IS NOT NULL THEN
  definition := pg_get_functiondef(f);
  IF position(old_csrf IN definition) > 0 AND position(old_decl IN definition) > 0
   AND position(old_tail IN definition) > 0 THEN
   EXECUTE replace(replace(replace(definition, old_csrf, new_csrf), old_decl, new_decl), old_tail, new_tail);
  END IF;
 END IF;
END $attention_proposal_refresh$;
-- ATTENTION_PROPOSAL_REFRESH_END

-- ATTENTION_DECAY_REFRESH_BEGIN
-- bu-s11n0s.8 S4: an installed dashboard_attention.api gains decay_state (read, no CSRF) and
-- clause_keep (session + CSRF), and an installed evaluate skips dormant clauses. Both are
-- rewritten in place by replacing exactly the guard/tail text; owner, proconfig and EXECUTE
-- grants are otherwise kept. Idempotent: a rewritten body no longer carries the old text.
DO $attention_decay_refresh$
DECLARE f regprocedure := to_regprocedure('dashboard_attention.api(text,jsonb)'); definition text;
 g regprocedure := to_regprocedure('dashboard_attention.evaluate(jsonb)');
 old_csrf constant text := E'IF action NOT IN(''clause_list'',''proposal_list'') AND NOT EXISTS(SELECT FROM dashboard_auth.csrf';
 new_csrf constant text := E'IF action NOT IN(''clause_list'',''proposal_list'',''decay_state'') AND NOT EXISTS(SELECT FROM dashboard_auth.csrf';
 old_tail constant text := E'   RETURN jsonb_build_object(''id'',c);\n  END IF;\n  RETURN ''{"error":"INVALID_REQUEST"}'';\n END';
 new_tail constant text := E'   RETURN jsonb_build_object(''id'',c);\n  ELSIF action=''decay_state'' THEN\n   RETURN jsonb_build_object(''decay'',COALESCE((SELECT jsonb_agg(jsonb_build_object(''clause_id'',d.clause_id,\n    ''state'',d.state,''changed_at'',d.changed_at) ORDER BY d.changed_at DESC)\n    FROM dashboard_attention.clause_decay d JOIN public.break_through_clauses k ON k.id=d.clause_id\n    WHERE k.revoked_at IS NULL),''[]''::jsonb));\n  ELSIF action=''clause_keep'' THEN\n   UPDATE dashboard_attention.clause_decay d SET state=''kept'',changed_at=t\n    FROM public.break_through_clauses k WHERE k.id=d.clause_id AND k.revoked_at IS NULL\n    AND d.clause_id=(p->>''id'')::uuid AND d.state IN(''asked'',''dormant'') RETURNING d.clause_id INTO c;\n   IF c IS NULL THEN RETURN ''{"error":"INVALID_REQUEST"}''; END IF;\n   RETURN jsonb_build_object(''id'',c);\n  END IF;\n  RETURN ''{"error":"INVALID_REQUEST"}'';\n END';
 old_eval constant text := E'   AND (security_kind IS NULL OR security_kind=p->>''security_kind'') ORDER BY created_at,id LIMIT 1;';
 new_eval constant text := E'   AND (security_kind IS NULL OR security_kind=p->>''security_kind'')\n   AND NOT EXISTS(SELECT FROM dashboard_attention.clause_decay d\n    WHERE d.clause_id=public.break_through_clauses.id AND d.state=''dormant'') ORDER BY created_at,id LIMIT 1;';
BEGIN
 IF f IS NOT NULL AND to_regclass('dashboard_attention.clause_decay') IS NOT NULL THEN
  definition := pg_get_functiondef(f);
  IF position(old_csrf IN definition) > 0 AND position(old_tail IN definition) > 0 THEN
   EXECUTE replace(replace(definition, old_csrf, new_csrf), old_tail, new_tail);
  END IF;
 END IF;
 IF g IS NOT NULL AND to_regclass('dashboard_attention.clause_decay') IS NOT NULL THEN
  definition := pg_get_functiondef(g);
  IF position(old_eval IN definition) > 0 THEN
   EXECUTE replace(definition, old_eval, new_eval);
  END IF;
 END IF;
END $attention_decay_refresh$;
-- ATTENTION_DECAY_REFRESH_END

-- ATTENTION_DIGEST_REFRESH_BEGIN
-- bu-jv1moa.8 (core_334): the candidate definition digest ignores the delivery
-- lane and claim columns, so a candidate remembered before core_334 keeps its
-- origin and claim churn never changes it. install_interface creates these two
-- functions only on a first install; an installed pair is rewritten here, in
-- place, by replacing exactly the exclusion array (body, owner, proconfig and
-- EXECUTE grants are otherwise kept). Idempotent: a rewritten body no longer
-- carries the old array. core_334 refuses to run until this has been applied.
DO $attention_digest_refresh$
DECLARE f regprocedure; definition text;
 old_array constant text := 'ARRAY[''status'',''delivered_at'',''delivery_attempt_count'',''metadata'',''delivery_ref'']';
 new_array constant text := 'ARRAY[''status'',''delivered_at'',''delivery_attempt_count'',''metadata'',''delivery_ref'',''lane'',''deliver_after'',''claim_id'',''claimed_at'',''attempt_started_at'']';
BEGIN
 FOREACH f IN ARRAY ARRAY[to_regprocedure('dashboard_attention.remember(uuid,jsonb)'),
  to_regprocedure('dashboard_attention.candidate_origin(uuid)')] LOOP
  CONTINUE WHEN f IS NULL;
  definition := pg_get_functiondef(f);
  IF position(old_array IN definition) > 0 THEN
   EXECUTE replace(definition, old_array, new_array);
  END IF;
 END LOOP;
END $attention_digest_refresh$;
-- ATTENTION_DIGEST_REFRESH_END

-- D13 fixed step-up interface. Roles/objects are staged ONLY by this existing
-- privileged bootstrap; ordinary core_277 can invoke no-input installers only.
DO $stepup_bootstrap$
DECLARE owner_name name; migration_name name := COALESCE(NULLIF(
 current_setting('butlers.connecting_user',true),''),'butlers')::name;
BEGIN
 IF current_user=migration_name OR NOT (SELECT rolsuper FROM pg_roles WHERE rolname=current_user)
  THEN RAISE EXCEPTION 'step-up bootstrap requires the distinct privileged bootstrap'; END IF;
 IF NOT EXISTS(SELECT FROM pg_roles WHERE rolname='dashboard_stepup_owner') THEN
  CREATE ROLE dashboard_stepup_owner NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
  COMMENT ON ROLE dashboard_stepup_owner IS 'butlers:dashboard-stepup:core_277';
 END IF;
 IF EXISTS(SELECT FROM pg_roles WHERE rolname='dashboard_stepup_owner' AND
  (rolcanlogin OR rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls
   OR shobj_description(oid,'pg_authid') IS DISTINCT FROM 'butlers:dashboard-stepup:core_277'))
  OR EXISTS(SELECT FROM pg_auth_members WHERE roleid='dashboard_stepup_owner'::regrole
   OR member='dashboard_stepup_owner'::regrole) THEN
  RAISE EXCEPTION 'step-up owner must be isolated'; END IF;
 IF to_regnamespace('dashboard_stepup') IS NULL THEN
  CREATE SCHEMA dashboard_stepup;
  COMMENT ON SCHEMA dashboard_stepup IS 'butlers:dashboard-stepup:core_277';
 ELSE
  SELECT r.rolname INTO owner_name FROM pg_namespace n JOIN pg_roles r ON r.oid=n.nspowner
   WHERE n.nspname='dashboard_stepup' AND r.rolsuper
    AND obj_description(n.oid,'pg_namespace')='butlers:dashboard-stepup:core_277';
  IF owner_name IS NULL THEN RAISE EXCEPTION 'step-up bootstrap schema is untrusted'; END IF;
  PERFORM set_config('role',owner_name,false);
 END IF;
 REVOKE ALL ON SCHEMA dashboard_stepup FROM PUBLIC;
 IF to_regclass('dashboard_stepup.bootstrap_configuration') IS NOT NULL AND EXISTS(
  SELECT FROM pg_class WHERE oid=to_regclass('dashboard_stepup.bootstrap_configuration')
   AND (relkind<>'r' OR relowner<>(SELECT nspowner FROM pg_namespace WHERE nspname='dashboard_stepup')))
  THEN RAISE EXCEPTION 'step-up bootstrap configuration is untrusted'; END IF;
 CREATE TABLE IF NOT EXISTS dashboard_stepup.bootstrap_configuration(
  singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton), migration_role name NOT NULL,
  bootstrap_role name NOT NULL
 );
 REVOKE ALL ON TABLE dashboard_stepup.bootstrap_configuration FROM PUBLIC;
 INSERT INTO dashboard_stepup.bootstrap_configuration(singleton,migration_role,bootstrap_role)
  VALUES(true,migration_name,current_user) ON CONFLICT(singleton) DO NOTHING;
 IF NOT EXISTS(SELECT FROM dashboard_stepup.bootstrap_configuration WHERE singleton
  AND migration_role=migration_name AND bootstrap_role=current_user)
  THEN RAISE EXCEPTION 'step-up bootstrap identity changed'; END IF;
 -- Never replace an ordinary-login-owned function or adopt hostile objects.
 IF EXISTS(SELECT FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
  WHERE n.nspname='dashboard_stepup' AND p.proowner NOT IN(n.nspowner,'dashboard_stepup_owner'::regrole))
  OR EXISTS(SELECT FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
  WHERE n.nspname='dashboard_stepup' AND c.relkind IN('r','p')
   AND c.relowner NOT IN(n.nspowner,'dashboard_stepup_owner'::regrole)) THEN
  RAISE EXCEPTION 'step-up object ownership is untrusted'; END IF;
END $stepup_bootstrap$;

CREATE OR REPLACE FUNCTION dashboard_stepup.finalize_interface() RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $finalize$
DECLARE migration_name name; grantee name; schema_owner oid; owner_oid oid;
BEGIN
 SELECT migration_role INTO STRICT migration_name FROM dashboard_stepup.bootstrap_configuration WHERE singleton;
 SELECT nspowner INTO STRICT schema_owner FROM pg_namespace WHERE nspname='dashboard_stepup';
 owner_oid := 'dashboard_stepup_owner'::regrole;
 IF NOT (SELECT rolsuper FROM pg_roles WHERE oid=schema_owner)
  OR EXISTS(SELECT FROM pg_roles WHERE oid=owner_oid AND
   (rolcanlogin OR rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls))
  OR EXISTS(SELECT FROM pg_auth_members WHERE roleid=owner_oid OR member=owner_oid)
  THEN RAISE EXCEPTION 'step-up owner is untrusted'; END IF;
 IF to_regclass('dashboard_stepup.bindings') IS NULL
  OR to_regprocedure('dashboard_stepup.ceremony(text,jsonb)') IS NULL
  OR to_regprocedure('dashboard_stepup.consume(text,text,text,text,text,text,text,jsonb)') IS NULL
  THEN RAISE EXCEPTION 'step-up interface is incomplete'; END IF;
 IF EXISTS(SELECT FROM pg_class WHERE oid='dashboard_stepup.bindings'::regclass
   AND (relkind<>'r' OR relowner<>owner_oid))
  OR EXISTS(SELECT FROM pg_proc WHERE oid IN(
   'dashboard_stepup.ceremony(text,jsonb)'::regprocedure,
   'dashboard_stepup.consume(text,text,text,text,text,text,text,jsonb)'::regprocedure)
   AND (proowner<>owner_oid OR NOT prosecdef OR
    proconfig IS DISTINCT FROM ARRAY['search_path=pg_catalog, pg_temp']::text[]))
  THEN RAISE EXCEPTION 'step-up interface provenance is untrusted'; END IF;
 -- Existing auth state is only a projection/locking input. New runtime roles
 -- receive no auth API, host, private table or credential access.
 GRANT USAGE ON SCHEMA dashboard_auth TO dashboard_stepup_owner;
 GRANT SELECT ON dashboard_auth.instance,dashboard_auth.sessions,
  dashboard_auth.credentials,dashboard_auth.ceremonies TO dashboard_stepup_owner;
 GRANT UPDATE(singleton) ON dashboard_auth.instance TO dashboard_stepup_owner;
 GRANT UPDATE(counter,backup_state) ON dashboard_auth.credentials TO dashboard_stepup_owner;
 GRANT INSERT,UPDATE ON dashboard_auth.ceremonies TO dashboard_stepup_owner;
 GRANT USAGE ON SCHEMA dashboard_stepup TO dashboard_stepup_owner,dashboard_auth_api;
 REVOKE CREATE ON SCHEMA dashboard_stepup FROM dashboard_stepup_owner,dashboard_auth_api;
 FOR grantee IN
  SELECT DISTINCT r.rolname FROM pg_class c
   CROSS JOIN LATERAL aclexplode(COALESCE(c.relacl,acldefault('r',c.relowner))) a
   JOIN pg_roles r ON r.oid=a.grantee
   WHERE c.oid='dashboard_stepup.bindings'::regclass AND a.grantee<>owner_oid
 LOOP
  EXECUTE format('REVOKE ALL ON TABLE dashboard_stepup.bindings FROM %I',grantee);
 END LOOP;
 FOR grantee IN
  SELECT DISTINCT r.rolname FROM pg_proc p
   CROSS JOIN LATERAL aclexplode(COALESCE(p.proacl,acldefault('f',p.proowner))) a
   JOIN pg_roles r ON r.oid=a.grantee
   WHERE p.oid IN('dashboard_stepup.ceremony(text,jsonb)'::regprocedure,
    'dashboard_stepup.consume(text,text,text,text,text,text,text,jsonb)'::regprocedure)
    AND a.grantee<>owner_oid
 LOOP
  EXECUTE format('REVOKE ALL ON FUNCTION dashboard_stepup.ceremony(text,jsonb),dashboard_stepup.consume(text,text,text,text,text,text,text,jsonb) FROM %I',grantee);
 END LOOP;
 REVOKE ALL ON TABLE dashboard_stepup.bindings FROM PUBLIC,dashboard_auth_api;
 REVOKE ALL ON FUNCTION dashboard_stepup.ceremony(text,jsonb) FROM PUBLIC;
 GRANT EXECUTE ON FUNCTION dashboard_stepup.ceremony(text,jsonb) TO dashboard_auth_api;
 REVOKE ALL ON FUNCTION dashboard_stepup.consume(text,text,text,text,text,text,text,jsonb) FROM PUBLIC,dashboard_auth_api;
 FOR grantee IN SELECT rolname FROM pg_roles WHERE rolname=migration_name OR rolname IN(
  'butler_chronicler_rw','butler_concierge_rw','butler_education_rw','butler_finance_rw',
  'butler_general_rw','butler_health_rw','butler_home_rw','butler_lifestyle_rw',
  'butler_messenger_rw','butler_qa_rw','butler_relationship_rw','butler_switchboard_rw',
  'butler_travel_rw','butler_calendar_rw') LOOP
  EXECUTE format('GRANT USAGE ON SCHEMA dashboard_stepup TO %I',grantee);
  EXECUTE format('REVOKE ALL ON TABLE dashboard_stepup.bindings FROM %I',grantee);
  EXECUTE format('GRANT EXECUTE ON FUNCTION dashboard_stepup.consume(text,text,text,text,text,text,text,jsonb) TO %I',grantee);
 END LOOP;
 -- Hashed authorization bindings and closed durable result references only: no
 -- raw nonce, challenge, credential or new private application payload. The
 -- unchanged ordinary dump can preserve ALL rows without a read-policy bypass.
 EXECUTE format('GRANT SELECT ON TABLE dashboard_stepup.bindings,dashboard_stepup.bootstrap_configuration TO %I',migration_name);
 EXECUTE format('GRANT USAGE ON SCHEMA dashboard_stepup TO %I',migration_name);
 GRANT SELECT ON dashboard_stepup.bootstrap_configuration TO dashboard_stepup_owner;
END $finalize$;
REVOKE ALL ON FUNCTION dashboard_stepup.finalize_interface() FROM PUBLIC;

-- The two consumer routines, defined once. install_interface creates them on
-- a first installation; upgrade_interface replaces them in place on an
-- existing one (bu-dhloi1.29). CREATE OR REPLACE keeps each routine's owner
-- and ACL; finalize_interface then re-asserts both.
CREATE OR REPLACE FUNCTION dashboard_stepup.install_routines() RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $routines$
BEGIN
 IF to_regclass('dashboard_stepup.bindings') IS NULL
  THEN RAISE EXCEPTION 'step-up routines require the bindings store'; END IF;
CREATE OR REPLACE FUNCTION dashboard_stepup.ceremony(action text,p jsonb) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $ceremony$
DECLARE
 s dashboard_auth.instance%ROWTYPE; se dashboard_auth.sessions%ROWTYPE;
 q dashboard_auth.ceremonies%ROWTYPE; k dashboard_auth.credentials%ROWTYPE;
 b dashboard_stepup.bindings%ROWTYPE; t timestamptz;
BEGIN
 -- The same singleton serializes login/logout, recovery, issuance and consume.
 SELECT * INTO s FROM dashboard_auth.instance WHERE singleton FOR UPDATE;
 t := clock_timestamp();
 IF NOT FOUND OR s.state<>'keyless_enrolled' OR s.key_generation IS NOT NULL
  OR s.origin IS DISTINCT FROM p->>'origin' OR s.rp_id IS DISTINCT FROM p->>'rp_id'
  OR s.origin IS NULL OR p->>'key_generation' IS NOT NULL THEN
  RETURN '{"error":"FORBIDDEN"}'; END IF;
 SELECT * INTO se FROM dashboard_auth.sessions WHERE digest=p->>'session_digest';
 IF NOT FOUND OR se.revoked OR se.expires_at<=t OR se.credential_epoch<>s.credential_epoch
  OR se.session_epoch<>s.session_epoch THEN RETURN '{"error":"UNAUTHORIZED"}'; END IF;
 SELECT * INTO k FROM dashboard_auth.credentials
  WHERE active AND credential_epoch=s.credential_epoch FOR UPDATE;
 IF NOT FOUND THEN RETURN '{"error":"AUTH_UNAVAILABLE"}'; END IF;
 IF action='options' THEN
  IF NOT p ?& ARRAY['kind','request_digest','action_digest','ceremony_id','challenge','target','namespace']
   OR p->>'kind' NOT IN ('create','from_action','approve_with_rule','promotion','contain','policy_loosen','mode_loosen')
   OR p->>'request_digest' !~ '^[0-9a-f]{64}$' OR p->>'action_digest' !~ '^[0-9a-f]{64}$'
   OR p->>'ceremony_id' !~ '^[A-Za-z0-9_-]{43}$' OR p->>'challenge' !~ '^[A-Za-z0-9_-]{43}$'
   OR length(p->>'target') NOT BETWEEN 1 AND 128
   OR length(p->>'namespace') NOT BETWEEN 3 AND 256
   OR left(p->>'namespace',length(current_database())+1)
      IS DISTINCT FROM current_database()||':' THEN
   RETURN '{"error":"BAD_REQUEST"}'; END IF;
  IF (SELECT count(*) FROM dashboard_stepup.bindings WHERE expires_at>t
        AND consumed_at IS NULL AND NOT revoked AND session_digest=se.digest)>=16
   OR (SELECT count(*) FROM dashboard_stepup.bindings WHERE expires_at>t
        AND consumed_at IS NULL AND NOT revoked)>=256 THEN
   RETURN '{"error":"RATE_LIMITED"}'; END IF;
  INSERT INTO dashboard_auth.ceremonies(id,context_digest,operation,credential_epoch,
   session_epoch,challenge,user_handle,expires_at)
  VALUES(p->>'ceremony_id',se.digest,'login',s.credential_epoch,s.session_epoch,
   p->>'challenge',k.user_handle,LEAST(se.expires_at,t+interval '5 minutes')) RETURNING * INTO q;
  INSERT INTO dashboard_stepup.bindings(id,session_digest,credential_epoch,session_epoch,
   kind,target,request_digest,action_digest,namespace,expires_at)
  VALUES(q.id,se.digest,s.credential_epoch,s.session_epoch,p->>'kind',p->>'target',
   p->>'request_digest',p->>'action_digest',p->>'namespace',q.expires_at);
  RETURN to_jsonb(q);
 END IF;
 IF action='revoke' THEN
  UPDATE dashboard_stepup.bindings SET revoked=true
   WHERE session_digest=se.digest AND nonce_digest=p->>'nonce_digest';
  RETURN '{}';
 END IF;
 IF action NOT IN ('snapshot','finish') THEN RETURN '{"error":"BAD_REQUEST"}'; END IF;
 SELECT * INTO b FROM dashboard_stepup.bindings WHERE id=p->>'ceremony_id' FOR UPDATE;
 t := clock_timestamp();
 IF NOT FOUND OR b.session_digest<>se.digest OR b.revoked OR b.nonce_digest IS NOT NULL
  OR b.expires_at<=t OR b.credential_epoch<>s.credential_epoch OR b.session_epoch<>s.session_epoch
  THEN RETURN '{"error":"AUTH_RESTART_REQUIRED"}'; END IF;
 SELECT * INTO q FROM dashboard_auth.ceremonies WHERE id=b.id FOR UPDATE;
 t := clock_timestamp();
 IF NOT FOUND OR q.consumed OR q.context_digest<>se.digest OR q.operation<>'login'
  OR q.credential_epoch<>s.credential_epoch OR q.session_epoch<>s.session_epoch
  OR q.expires_at<=t OR se.expires_at<=t THEN RETURN '{"error":"AUTH_RESTART_REQUIRED"}'; END IF;
 IF action='snapshot' THEN
  RETURN jsonb_build_object('ceremony',to_jsonb(q),'credential',to_jsonb(k));
 END IF;
 IF NOT p ?& ARRAY['challenge','credential_epoch','credential_id','backup_eligible','backup_state','counter','nonce_digest']
  OR p->>'challenge' IS DISTINCT FROM q.challenge
  OR (p->>'credential_epoch')::bigint IS DISTINCT FROM s.credential_epoch
  OR p->>'credential_id' IS DISTINCT FROM k.credential_id
  OR (p->>'backup_eligible')::boolean IS DISTINCT FROM k.backup_eligible
  OR ((p->>'backup_state')::boolean AND NOT k.backup_eligible)
  OR (p->>'counter')::bigint<0
  OR (NOT k.backup_eligible AND (k.counter>0 OR (p->>'counter')::bigint>0)
      AND (p->>'counter')::bigint<=k.counter)
  OR p->>'nonce_digest' !~ '^[0-9a-f]{64}$' THEN RETURN '{"error":"UNAUTHORIZED"}'; END IF;
 -- These fields are accepted only from the restricted crypto-verifying service.
 UPDATE dashboard_auth.credentials SET counter=GREATEST(counter,(p->>'counter')::bigint),
  backup_state=(p->>'backup_state')::boolean WHERE credential_epoch=s.credential_epoch;
 UPDATE dashboard_auth.ceremonies SET consumed=true WHERE id=q.id;
 UPDATE dashboard_stepup.bindings SET nonce_digest=p->>'nonce_digest' WHERE id=b.id;
 RETURN jsonb_build_object('expires_at',b.expires_at);
END $ceremony$;
ALTER FUNCTION dashboard_stepup.ceremony(text,jsonb) OWNER TO dashboard_stepup_owner;
REVOKE ALL ON FUNCTION dashboard_stepup.ceremony(text,jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION dashboard_stepup.ceremony(text,jsonb) TO dashboard_auth_api;

CREATE OR REPLACE FUNCTION dashboard_stepup.consume(
 phase text,raw_nonce text,session_digest text,kind text,target text,
 request_digest text,action_digest text,result jsonb
) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $consume$
DECLARE s dashboard_auth.instance%ROWTYPE; se dashboard_auth.sessions%ROWTYPE;
 b dashboard_stepup.bindings%ROWTYPE; t timestamptz;
BEGIN
 -- A stored hash is never bearer authority. Only the unpersisted 32-byte nonce
 -- from a completed fresh WebAuthn assertion can reach its hash-indexed row.
 IF raw_nonce IS NULL OR raw_nonce !~ '^[A-Za-z0-9_-]{43}$'
  OR phase NOT IN ('begin','finish') THEN RETURN '{"state":"refused"}'; END IF;
 SELECT * INTO s FROM dashboard_auth.instance WHERE singleton FOR SHARE;
 t := clock_timestamp();
 IF NOT FOUND OR s.state<>'keyless_enrolled' OR s.key_generation IS NOT NULL
  THEN RETURN '{"state":"refused"}'; END IF;
 SELECT * INTO se FROM dashboard_auth.sessions x WHERE x.digest=consume.session_digest;
 IF NOT FOUND OR se.revoked OR se.expires_at<=t OR se.credential_epoch<>s.credential_epoch
  OR se.session_epoch<>s.session_epoch THEN RETURN '{"state":"refused"}'; END IF;
 SELECT * INTO b FROM dashboard_stepup.bindings x
  WHERE x.nonce_digest=encode(sha256(convert_to(raw_nonce,'UTF8')),'hex') FOR UPDATE;
 t := clock_timestamp();
 IF NOT FOUND OR b.session_digest<>se.digest OR b.revoked OR se.expires_at<=t
  OR b.credential_epoch<>s.credential_epoch OR b.session_epoch<>s.session_epoch
  OR b.kind IS DISTINCT FROM kind OR b.target IS DISTINCT FROM target
  OR b.request_digest IS DISTINCT FROM request_digest THEN RETURN '{"state":"refused"}'; END IF;
 -- Own successful source-state changes do not hide the immutable receipt.
 -- No new transition occurs on this path, even if the nonce has since expired.
 IF phase='begin' AND b.result IS NOT NULL THEN
  RETURN jsonb_build_object('state','completed','result',b.result);
 END IF;
 IF b.expires_at<=t OR b.action_digest IS DISTINCT FROM action_digest
  THEN RETURN '{"state":"refused"}'; END IF;
 IF phase='begin' THEN
  IF b.consumed_at IS NOT NULL THEN RETURN '{"state":"refused"}'; END IF;
  UPDATE dashboard_stepup.bindings SET consumed_at=t,consumed_tx=txid_current() WHERE id=b.id;
  RETURN '{"state":"admitted"}';
 END IF;
 IF b.consumed_tx IS DISTINCT FROM txid_current() OR b.result IS NOT NULL
  OR result IS NULL OR jsonb_typeof(result)<>'object' OR octet_length(result::text)>512
  OR (SELECT array_agg(k ORDER BY k) FROM jsonb_object_keys(result) k)
     IS DISTINCT FROM ARRAY['id','kind','rule_id','version']::text[]
  OR result->'version' IS DISTINCT FROM '1'::jsonb
  OR jsonb_typeof(result->'id') IS DISTINCT FROM 'string'
  OR jsonb_typeof(result->'rule_id') IS DISTINCT FROM 'string'
  OR jsonb_typeof(result->'kind') IS DISTINCT FROM 'string'
  OR result->>'kind' IS DISTINCT FROM kind
  OR result->>'id' !~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
  OR (kind<>'mode_loosen'
      AND result->>'rule_id' !~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')
  OR (kind IN ('create','from_action') AND result->>'id' IS DISTINCT FROM result->>'rule_id')
  OR (kind IN ('approve_with_rule','promotion') AND result->>'id' IS DISTINCT FROM target)
  OR (kind='contain' AND result->>'id' IS DISTINCT FROM result->>'rule_id')
  OR (kind='policy_loosen' AND result->>'rule_id' IS DISTINCT FROM split_part(target,':',1))
  -- mode_loosen (bu-dhloi1.21): the overlay (sw_076) or entry (sw_077) row the step-up bound, mode:new-version.
  OR (kind='mode_loosen' AND (result->>'rule_id' !~ '^[a-z_]{1,32}:[1-9][0-9]{0,18}$'
      OR result->>'rule_id' IS DISTINCT FROM split_part(target,':',1)||':'||split_part(target,':',2)))
  THEN RETURN '{"state":"refused"}'; END IF;
 UPDATE dashboard_stepup.bindings x SET result=consume.result WHERE x.id=b.id;
 RETURN jsonb_build_object('state','completed');
END $consume$;
ALTER FUNCTION dashboard_stepup.consume(text,text,text,text,text,text,text,jsonb)
 OWNER TO dashboard_stepup_owner;
REVOKE ALL ON FUNCTION dashboard_stepup.consume(text,text,text,text,text,text,text,jsonb) FROM PUBLIC,dashboard_auth_api;
END $routines$;
REVOKE ALL ON FUNCTION dashboard_stepup.install_routines() FROM PUBLIC;

CREATE OR REPLACE FUNCTION dashboard_stepup.install_interface() RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $install$
DECLARE auth_owner oid; migration_name name;
BEGIN
 SELECT migration_role INTO STRICT migration_name FROM dashboard_stepup.bootstrap_configuration WHERE singleton;
 SELECT nspowner INTO auth_owner FROM pg_namespace WHERE nspname='dashboard_auth'
  AND obj_description(oid,'pg_namespace')='butlers:dashboard-owner-auth:core_240';
 IF auth_owner IS NULL OR (auth_owner<>migration_name::regrole
  AND NOT (SELECT rolsuper FROM pg_roles WHERE oid=auth_owner))
  OR to_regclass('dashboard_auth.instance') IS NULL OR to_regclass('dashboard_auth.sessions') IS NULL
  OR to_regclass('dashboard_auth.credentials') IS NULL OR to_regclass('dashboard_auth.ceremonies') IS NULL
  THEN RAISE EXCEPTION 'step-up requires existing trusted owner authentication'; END IF;
 IF to_regclass('dashboard_stepup.bindings') IS NOT NULL
  OR to_regprocedure('dashboard_stepup.ceremony(text,jsonb)') IS NOT NULL
  OR to_regprocedure('dashboard_stepup.consume(text,text,text,text,text,text,text,jsonb)') IS NOT NULL
  THEN RAISE EXCEPTION 'step-up interface must be absent before first installation'; END IF;
 GRANT CREATE ON SCHEMA dashboard_stepup TO dashboard_stepup_owner;
CREATE TABLE dashboard_stepup.bindings (
 id text PRIMARY KEY,
 session_digest text NOT NULL CHECK(session_digest ~ '^[0-9a-f]{64}$'),
 credential_epoch bigint NOT NULL, session_epoch bigint NOT NULL,
 kind text NOT NULL CHECK(kind IN ('create','from_action','approve_with_rule','promotion','contain','policy_loosen','mode_loosen')),
 target text NOT NULL, request_digest text NOT NULL CHECK(request_digest ~ '^[0-9a-f]{64}$'),
 action_digest text NOT NULL CHECK(action_digest ~ '^[0-9a-f]{64}$'),
 namespace text NOT NULL, expires_at timestamptz NOT NULL,
 nonce_digest text UNIQUE CHECK(nonce_digest ~ '^[0-9a-f]{64}$'),
 revoked boolean NOT NULL DEFAULT false,
 consumed_at timestamptz, consumed_tx bigint, result jsonb,
 created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 CHECK((consumed_at IS NULL)=(consumed_tx IS NULL)),
 CHECK(result IS NULL OR (consumed_at IS NOT NULL AND jsonb_typeof(result)='object'))
);
ALTER TABLE dashboard_stepup.bindings OWNER TO dashboard_stepup_owner;
REVOKE ALL ON TABLE dashboard_stepup.bindings FROM PUBLIC,dashboard_auth_api;

 PERFORM dashboard_stepup.install_routines();

 PERFORM dashboard_stepup.finalize_interface();
END $install$;
REVOKE ALL ON FUNCTION dashboard_stepup.install_interface() FROM PUBLIC;

CREATE OR REPLACE FUNCTION dashboard_stepup.deactivate_interface() RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $deactivate$
DECLARE grantee name;
BEGIN
 -- Durable past receipts survive rollback; no old nonce can become a fresh
 -- authorization on reinstallation. No old image is authorized by downgrade.
 UPDATE dashboard_stepup.bindings SET revoked=true WHERE result IS NULL;
 FOR grantee IN SELECT DISTINCT r.rolname FROM pg_proc p
  CROSS JOIN LATERAL aclexplode(COALESCE(p.proacl,acldefault('f',p.proowner))) a
  JOIN pg_roles r ON r.oid=a.grantee WHERE
  p.oid='dashboard_stepup.consume(text,text,text,text,text,text,text,jsonb)'::regprocedure
  AND r.rolname<>'dashboard_stepup_owner' LOOP
  EXECUTE format('REVOKE ALL ON FUNCTION dashboard_stepup.consume(text,text,text,text,text,text,text,jsonb) FROM %I',grantee);
 END LOOP;
END $deactivate$;
REVOKE ALL ON FUNCTION dashboard_stepup.deactivate_interface() FROM PUBLIC;

-- Bring an existing installation to this file's closed consumer catalog
-- (bu-dhloi1.29 added contain and policy_loosen; bu-dhloi1.21 added
-- mode_loosen). Idempotent and history
-- preserving: every past binding and receipt row stays as it is; only the
-- kind CHECK and the two routines are replaced, then finalize re-asserts
-- ownership, provenance and grants. Reached only from this privileged
-- bootstrap, never from an ordinary migration.
CREATE OR REPLACE FUNCTION dashboard_stepup.upgrade_interface() RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $upgrade$
BEGIN
 IF to_regclass('dashboard_stepup.bindings') IS NULL
  THEN RAISE EXCEPTION 'step-up upgrade requires an existing installation'; END IF;
 LOCK TABLE dashboard_stepup.bindings IN ACCESS EXCLUSIVE MODE;
 ALTER TABLE dashboard_stepup.bindings DROP CONSTRAINT IF EXISTS bindings_kind_check,
  ADD CONSTRAINT bindings_kind_check CHECK(kind IN
   ('create','from_action','approve_with_rule','promotion','contain','policy_loosen','mode_loosen'));
 PERFORM dashboard_stepup.install_routines();
 PERFORM dashboard_stepup.finalize_interface();
END $upgrade$;
REVOKE ALL ON FUNCTION dashboard_stepup.upgrade_interface() FROM PUBLIC;

DO $stepup_grant$
DECLARE migration_name name;
BEGIN
 SELECT migration_role INTO STRICT migration_name FROM dashboard_stepup.bootstrap_configuration WHERE singleton;
 EXECUTE format('GRANT USAGE ON SCHEMA dashboard_stepup TO %I',migration_name);
 EXECUTE format('GRANT SELECT ON TABLE dashboard_stepup.bootstrap_configuration TO %I',migration_name);
 EXECUTE format('GRANT EXECUTE ON FUNCTION dashboard_stepup.install_interface(),dashboard_stepup.finalize_interface(),dashboard_stepup.deactivate_interface() TO %I',migration_name);
 IF to_regclass('dashboard_stepup.bindings') IS NOT NULL THEN
  PERFORM dashboard_stepup.upgrade_interface();
 END IF;
END $stepup_grant$;
RESET ROLE;

-- ── Chronicler private-memory projection boundary ─────────────────────────
-- A public row id is the only input accepted by the two public visibility
-- interfaces. The fixed bootstrap-owned installer below is called by the core
-- migration and by every bootstrap replay; the private NOLOGIN role owns only
-- the narrow readers and never becomes a runtime role.
DO $chronicler_memory_roles$
DECLARE
    v_migration_role NAME := COALESCE(
        NULLIF(current_setting('butlers.connecting_user', true), ''), 'butlers'
    )::name;
    v_bootstrap_is_superuser BOOLEAN;
    v_schema_owner OID;
    v_bootstrap_owner OID;
BEGIN
    IF NOT COALESCE((SELECT rolsuper FROM pg_catalog.pg_roles
                     WHERE rolname = current_user), false)
       OR current_user::name = v_migration_role THEN
        RAISE EXCEPTION 'Chronicler memory boundary requires privileged init-db bootstrap';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles
                   WHERE rolname = 'chronicler_memory_owner') THEN
        EXECUTE 'CREATE ROLE chronicler_memory_owner '
            || 'NOLOGIN NOINHERIT NOSUPERUSER NOCREATEROLE NOCREATEDB '
            || 'NOREPLICATION NOBYPASSRLS';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles AS owner_role
        WHERE owner_role.rolname = 'chronicler_memory_owner'
          AND NOT owner_role.rolcanlogin AND NOT owner_role.rolinherit
          AND NOT owner_role.rolsuper AND NOT owner_role.rolcreaterole
          AND NOT owner_role.rolcreatedb AND NOT owner_role.rolreplication
          AND NOT owner_role.rolbypassrls
          AND NOT EXISTS (
              SELECT 1 FROM pg_catalog.pg_auth_members AS membership
              WHERE membership.roleid = owner_role.oid OR membership.member = owner_role.oid
          )
    ) THEN
        RAISE EXCEPTION 'Chronicler memory definer owner is not fixed and membership-free';
    END IF;
    IF pg_catalog.to_regnamespace('chronicler_memory_admin') IS NULL THEN
        EXECUTE pg_catalog.format(
            'CREATE SCHEMA chronicler_memory_admin AUTHORIZATION %I', current_user
        );
    END IF;
    SELECT namespace.nspowner, bootstrap.rolsuper
      INTO v_schema_owner, v_bootstrap_is_superuser
      FROM pg_catalog.pg_namespace AS namespace
      JOIN pg_catalog.pg_roles AS bootstrap ON bootstrap.oid = namespace.nspowner
     WHERE namespace.nspname = 'chronicler_memory_admin';
    IF v_schema_owner IS NULL OR NOT COALESCE(v_bootstrap_is_superuser, false) THEN
        RAISE EXCEPTION 'Chronicler memory installer schema is not bootstrap-owned';
    END IF;
    SELECT oid INTO STRICT v_bootstrap_owner
      FROM pg_catalog.pg_roles WHERE rolname = current_user;
    IF EXISTS (
        SELECT 1
        FROM pg_proc AS admin_function
        JOIN pg_namespace AS admin_schema
          ON admin_schema.oid = admin_function.pronamespace
        WHERE admin_schema.nspname = 'chronicler_memory_admin'
          AND admin_function.proname IN ('install_interface', 'finalize_interface')
          AND admin_function.pronargs = 0
          AND admin_function.proowner <> v_bootstrap_owner
    ) THEN
        RAISE EXCEPTION
            'Chronicler memory admin interface function is not owned by the bootstrap role';
    END IF;
    REVOKE ALL ON SCHEMA chronicler_memory_admin FROM PUBLIC;
END;
$chronicler_memory_roles$;

CREATE OR REPLACE FUNCTION chronicler_memory_admin.install_interface()
RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $chronicler_install$
BEGIN
    IF pg_catalog.to_regclass('public.memory_catalog') IS NULL
       OR pg_catalog.to_regclass('public.entity_graph_edges') IS NULL THEN
        RETURN;
    END IF;

    EXECUTE $ddl$
        CREATE OR REPLACE FUNCTION chronicler_memory_admin.projection_row_visible(
            p_projection_id uuid, p_is_graph boolean
        ) RETURNS boolean
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
        AS $body$
        DECLARE
            v_source_schema text;
            v_source_table text;
            v_source_id uuid;
            v_rows bigint;
            v_fact record;
            v_fact_date date;
            v_closed_through date;
            v_replay_epoch bigint;
            v_replay_ack bigint;
            v_blocked_reason text;
            v_timezone text;
            v_redacted boolean;
            v_pending boolean;
            v_reason boolean;
            v_detail jsonb;
            v_first date;
        BEGIN
            IF p_projection_id IS NULL OR p_is_graph IS NULL THEN
                RETURN false;
            END IF;
            IF p_is_graph THEN
                EXECUTE 'SELECT source_schema, source_table, source_id '
                     || 'FROM public.entity_graph_edges WHERE id = $1'
                  INTO v_source_schema, v_source_table, v_source_id USING p_projection_id;
            ELSE
                EXECUTE 'SELECT source_schema, source_table, source_id '
                     || 'FROM public.memory_catalog WHERE id = $1'
                  INTO v_source_schema, v_source_table, v_source_id USING p_projection_id;
            END IF;
            GET DIAGNOSTICS v_rows = ROW_COUNT;
            IF v_rows = 0 THEN
                RETURN false;
            END IF;
            IF v_source_schema IS DISTINCT FROM 'chronicler_mem'
               OR v_source_table IS DISTINCT FROM 'facts' THEN
                RETURN true;
            END IF;
            IF v_source_id IS NULL
               OR pg_catalog.to_regclass('chronicler_mem.facts') IS NULL THEN
                RETURN false;
            END IF;

            -- All private relation references stay dynamic: this function is
            -- installed before the optional chronicler_mem and chronicler chains.
            EXECUTE 'SELECT source_butler, predicate, content_authority, validity, '
                 || 'invalid_at, subject, tags, metadata '
                 || 'FROM chronicler_mem.facts WHERE id = $1'
              INTO v_fact USING v_source_id;
            GET DIAGNOSTICS v_rows = ROW_COUNT;
            IF v_rows = 0 THEN
                RETURN false;
            END IF;

            IF pg_catalog.to_regclass('chronicler.daily_repair_fact_dispositions')
               IS NOT NULL THEN
                EXECUTE 'SELECT EXISTS ('
                     || 'SELECT 1 FROM chronicler.daily_repair_fact_dispositions '
                     || 'WHERE fact_id = $1 AND disposition = ''disposed'' AND redacted)'
                  INTO v_redacted USING v_source_id;
                IF v_redacted THEN
                    RETURN false;
                END IF;
            END IF;

            IF v_fact.content_authority IN ('owner', 'owner_device') THEN
                RETURN true;
            END IF;
            IF v_fact.predicate NOT IN (
                'lane-skew', 'sleep-debt', 'revisit-low-confidence-block'
            ) THEN
                RETURN true;
            END IF;
            IF v_fact.source_butler IS DISTINCT FROM 'chronicler'
               OR v_fact.validity IS NULL
               OR v_fact.validity NOT IN ('active', 'fading')
               OR v_fact.invalid_at IS NOT NULL
               OR pg_catalog.jsonb_typeof(v_fact.metadata) IS DISTINCT FROM 'object'
               OR v_fact.metadata->>'source' IS DISTINCT FROM 'chronicler'
               OR pg_catalog.jsonb_typeof(v_fact.tags) IS DISTINCT FROM 'array' THEN
                RETURN false;
            END IF;

            IF v_fact.predicate = 'sleep-debt' THEN
                v_detail := v_fact.metadata->'as_of';
                IF pg_catalog.jsonb_typeof(v_detail) IS DISTINCT FROM 'string'
                   OR v_fact.subject IS DISTINCT FROM 'sleep'
                   OR pg_catalog.jsonb_typeof(v_fact.metadata->'debt_seconds') IS DISTINCT FROM 'number'
                   OR pg_catalog.jsonb_typeof(v_fact.metadata->'shortfall_days') IS DISTINCT FROM 'number'
                   OR pg_catalog.jsonb_typeof(v_fact.metadata->'window_days') IS DISTINCT FROM 'number'
                   OR NOT v_fact.tags @> '["chronicler-insight", "sleep-debt"]'::jsonb THEN
                    RETURN false;
                END IF;
                v_first := NULLIF(v_fact.metadata->>'as_of', '')::date;
            ELSIF v_fact.predicate = 'lane-skew' THEN
                v_detail := v_fact.metadata->'local_date';
                IF pg_catalog.jsonb_typeof(v_detail) IS DISTINCT FROM 'string'
                   OR COALESCE(v_fact.metadata->>'lane', '') = ''
                   OR v_fact.subject IS DISTINCT FROM (v_fact.metadata->>'lane' || ' lane')
                   OR v_fact.metadata->>'direction' IS NULL
                   OR v_fact.metadata->>'direction' NOT IN ('up', 'down')
                   OR pg_catalog.jsonb_typeof(v_fact.metadata->'seconds') IS DISTINCT FROM 'number'
                   OR NOT v_fact.tags @> pg_catalog.jsonb_build_array(
                       'chronicler-insight', 'lane-skew', v_fact.metadata->>'lane'
                   ) THEN
                    RETURN false;
                END IF;
                v_first := NULLIF(v_fact.metadata->>'local_date', '')::date;
            ELSE
                v_detail := v_fact.metadata->'local_date';
                IF pg_catalog.jsonb_typeof(v_detail) IS DISTINCT FROM 'string'
                   OR v_fact.metadata->>'flag_type' IS NULL
                   OR v_fact.metadata->>'flag_type' NOT IN ('feeder_dark', 'sleep_missing')
                   OR v_fact.metadata->>'severity' IS NULL
                   OR v_fact.subject IS DISTINCT FROM (
                       (v_fact.metadata->>'local_date') || ' ' || (v_fact.metadata->>'flag_type')
                   )
                   OR pg_catalog.jsonb_typeof(v_fact.metadata->'detail') IS DISTINCT FROM 'object'
                   OR NOT v_fact.tags @> pg_catalog.jsonb_build_array(
                       'chronicler-self-reminder', v_fact.metadata->>'flag_type'
                   ) THEN
                    RETURN false;
                END IF;
                v_first := NULLIF(v_fact.metadata->>'local_date', '')::date;
            END IF;

            -- Invalid dates are an unclassified source row. Other SQL/ACL errors
            -- are allowed to propagate instead of becoming an empty success.
            IF v_first IS NULL THEN
                RETURN false;
            END IF;
            v_fact_date := v_first;
            IF pg_catalog.to_regclass('chronicler.daily_repair_control') IS NULL
               OR pg_catalog.to_regclass('chronicler.daily_repair_days') IS NULL
               OR pg_catalog.to_regclass('chronicler.daily_repair_fact_dispositions') IS NULL
               OR pg_catalog.to_regclass('chronicler.daily_repair_source_redactions') IS NULL
               OR pg_catalog.to_regclass('chronicler.daily_repair_retention_spans') IS NULL
               OR pg_catalog.to_regclass('chronicler.episodes') IS NULL
               OR pg_catalog.to_regclass('chronicler.v_episodes_corrected') IS NULL THEN
                RETURN false;
            END IF;
            EXECUTE 'SELECT closed_through, replay_epoch, replay_ack, blocked_reason, timezone '
                 || 'FROM chronicler.daily_repair_control WHERE singleton'
              INTO v_closed_through, v_replay_epoch, v_replay_ack, v_blocked_reason, v_timezone;
            GET DIAGNOSTICS v_rows = ROW_COUNT;
            IF v_rows = 0 OR v_blocked_reason IS NOT NULL OR v_timezone IS NULL OR v_timezone = ''
               OR v_replay_epoch IS DISTINCT FROM v_replay_ack
               OR v_fact_date > v_closed_through THEN
                RETURN false;
            END IF;
            EXECUTE 'SELECT EXISTS ('
                 || 'SELECT 1 FROM chronicler.daily_repair_days '
                 || 'WHERE local_date = $1 AND facts_pending)'
              INTO v_pending USING v_fact_date;
            IF v_pending THEN
                RETURN false;
            END IF;

            EXECUTE 'SELECT disposition = ''disposed'' OR redacted '
                 || 'FROM chronicler.daily_repair_fact_dispositions '
                 || 'WHERE fact_id = $1 AND local_date = $2 '
                 || 'ORDER BY generation DESC LIMIT 1'
              INTO v_pending USING v_source_id, v_fact_date;
            GET DIAGNOSTICS v_rows = ROW_COUNT;
            IF v_rows > 0 AND v_pending THEN
                RETURN false;
            END IF;

            -- An admitted cursor and an unadmitted currently-expired source both
            -- hold the exact dependent day closed. The live source query is
            -- read-only and uses only the narrow columns granted by the 030
            -- finalizer; it prevents a timeout rollback from exposing old rows.
            EXECUTE 'SELECT EXISTS ('
                 || 'SELECT 1 FROM chronicler.daily_repair_retention_spans AS span '
                 || 'WHERE $1 BETWEEN span.cursor_date AND '
                 || 'LEAST(span.last_date + 28, $2))'
              INTO v_pending USING v_fact_date, v_closed_through;
            IF v_pending THEN
                RETURN false;
            END IF;
            EXECUTE $q$
                SELECT EXISTS (
                    SELECT 1
                    FROM chronicler.episodes AS raw
                    JOIN chronicler.v_episodes_corrected AS effective
                      ON effective.id = raw.id
                    CROSS JOIN chronicler.daily_repair_control AS control
                    WHERE (raw.privacy = 'restricted' OR raw.tombstone_at IS NOT NULL
                           OR (raw.retention_days IS NOT NULL
                               AND raw.start_at + pg_catalog.make_interval(days => raw.retention_days)
                                   < pg_catalog.clock_timestamp())
                           OR effective.privacy = 'restricted'
                           OR effective.tombstone_at IS NOT NULL
                           OR (effective.retention_days IS NOT NULL
                               AND effective.start_at + pg_catalog.make_interval(days => effective.retention_days)
                                   < pg_catalog.clock_timestamp()))
                      AND NOT EXISTS (
                          SELECT 1 FROM chronicler.daily_repair_source_redactions AS redaction
                          WHERE redaction.source_id = raw.id
                      )
                      AND (
                          $1 BETWEEN (raw.start_at AT TIME ZONE control.timezone)::date
                              AND LEAST(COALESCE(
                                  ((raw.end_at - interval '1 microsecond')
                                      AT TIME ZONE control.timezone)::date,
                                  control.closed_through), control.closed_through) + 28
                          OR $1 BETWEEN (effective.start_at AT TIME ZONE control.timezone)::date
                              AND LEAST(COALESCE(
                                  ((effective.end_at - interval '1 microsecond')
                                      AT TIME ZONE control.timezone)::date,
                                  control.closed_through), control.closed_through) + 28
                      )
                )
            $q$ INTO v_pending USING v_fact_date;
            IF v_pending THEN
                RETURN false;
            END IF;
            RETURN true;
        EXCEPTION
            WHEN invalid_datetime_format OR datetime_field_overflow THEN
                RETURN false;
        END
        $body$
    $ddl$;
    EXECUTE $ddl$
        CREATE OR REPLACE FUNCTION public.chronicler_catalog_row_visible(p_row_id uuid)
        RETURNS boolean LANGUAGE sql SECURITY DEFINER
        SET search_path = pg_catalog, pg_temp
        AS $body$
            SELECT chronicler_memory_admin.projection_row_visible(p_row_id, false)
        $body$
    $ddl$;
    EXECUTE $ddl$
        CREATE OR REPLACE FUNCTION public.chronicler_graph_row_visible(p_row_id uuid)
        RETURNS boolean LANGUAGE sql SECURITY DEFINER
        SET search_path = pg_catalog, pg_temp
        AS $body$
            SELECT chronicler_memory_admin.projection_row_visible(p_row_id, true)
        $body$
    $ddl$;

    EXECUTE $ddl$
        CREATE OR REPLACE FUNCTION public.guard_chronicler_catalog_identity()
        RETURNS trigger LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog
        AS $body$
        BEGIN
            IF TG_OP = 'INSERT' THEN
                IF NEW.source_schema = 'chronicler_mem' AND NEW.source_table = 'facts'
                   AND current_user IS DISTINCT FROM 'butler_chronicler_rw' THEN
                    RAISE EXCEPTION 'only Chronicler may create private-fact catalog pointers'
                        USING ERRCODE = '42501';
                END IF;
                RETURN NEW;
            END IF;
            IF ((OLD.source_schema = 'chronicler_mem' AND OLD.source_table = 'facts')
                OR (NEW.source_schema = 'chronicler_mem' AND NEW.source_table = 'facts'))
               AND (OLD.id IS DISTINCT FROM NEW.id
                    OR OLD.source_schema IS DISTINCT FROM NEW.source_schema
                    OR OLD.source_table IS DISTINCT FROM NEW.source_table
                    OR OLD.source_id IS DISTINCT FROM NEW.source_id)
               AND current_user IS DISTINCT FROM 'butler_chronicler_rw' THEN
                RAISE EXCEPTION 'only Chronicler may retarget private-fact catalog pointers'
                    USING ERRCODE = '42501';
            END IF;
            RETURN NEW;
        END
        $body$
    $ddl$;
    EXECUTE $ddl$
        CREATE OR REPLACE FUNCTION public.guard_chronicler_graph_identity()
        RETURNS trigger LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog
        AS $body$
        BEGIN
            IF TG_OP = 'INSERT' THEN
                IF NEW.source_schema = 'chronicler_mem' AND NEW.source_table = 'facts'
                   AND current_user IS DISTINCT FROM 'butler_chronicler_rw' THEN
                    RAISE EXCEPTION 'only Chronicler may create private-fact graph pointers'
                        USING ERRCODE = '42501';
                END IF;
                RETURN NEW;
            END IF;
            IF ((OLD.source_schema = 'chronicler_mem' AND OLD.source_table = 'facts')
                OR (NEW.source_schema = 'chronicler_mem' AND NEW.source_table = 'facts'))
               AND (OLD.id IS DISTINCT FROM NEW.id
                    OR OLD.source_schema IS DISTINCT FROM NEW.source_schema
                    OR OLD.source_table IS DISTINCT FROM NEW.source_table
                    OR OLD.source_id IS DISTINCT FROM NEW.source_id)
               AND current_user IS DISTINCT FROM 'butler_chronicler_rw' THEN
                RAISE EXCEPTION 'only Chronicler may retarget private-fact graph pointers'
                    USING ERRCODE = '42501';
            END IF;
            RETURN NEW;
        END
        $body$
    $ddl$;

    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_trigger AS trigger_row
        WHERE trigger_row.tgrelid = 'public.memory_catalog'::regclass
          AND trigger_row.tgname = 'chronicler_catalog_identity_guard'
          AND NOT trigger_row.tgisinternal
          AND trigger_row.tgfoid = 'public.guard_chronicler_catalog_identity()'::regprocedure
          AND trigger_row.tgenabled = 'O'
    ) THEN
        IF EXISTS (SELECT 1 FROM pg_catalog.pg_trigger AS trigger_row
                   WHERE trigger_row.tgrelid = 'public.memory_catalog'::regclass
                     AND trigger_row.tgname = 'chronicler_catalog_identity_guard'
                     AND NOT trigger_row.tgisinternal) THEN
            RAISE EXCEPTION 'unexpected Chronicler catalog identity trigger shape';
        END IF;
        CREATE TRIGGER chronicler_catalog_identity_guard
        BEFORE INSERT OR UPDATE ON public.memory_catalog
        FOR EACH ROW EXECUTE FUNCTION public.guard_chronicler_catalog_identity();
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_trigger AS trigger_row
        WHERE trigger_row.tgrelid = 'public.entity_graph_edges'::regclass
          AND trigger_row.tgname = 'chronicler_graph_identity_guard'
          AND NOT trigger_row.tgisinternal
          AND trigger_row.tgfoid = 'public.guard_chronicler_graph_identity()'::regprocedure
          AND trigger_row.tgenabled = 'O'
    ) THEN
        IF EXISTS (SELECT 1 FROM pg_catalog.pg_trigger AS trigger_row
                   WHERE trigger_row.tgrelid = 'public.entity_graph_edges'::regclass
                     AND trigger_row.tgname = 'chronicler_graph_identity_guard'
                     AND NOT trigger_row.tgisinternal) THEN
            RAISE EXCEPTION 'unexpected Chronicler graph identity trigger shape';
        END IF;
        CREATE TRIGGER chronicler_graph_identity_guard
        BEFORE INSERT OR UPDATE ON public.entity_graph_edges
        FOR EACH ROW EXECUTE FUNCTION public.guard_chronicler_graph_identity();
    END IF;
END
$chronicler_install$;
REVOKE ALL ON FUNCTION chronicler_memory_admin.install_interface() FROM PUBLIC;

CREATE OR REPLACE FUNCTION chronicler_memory_admin.finalize_interface()
RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $chronicler_finalize$
DECLARE
    v_bootstrap OID;
    v_owner OID;
    v_role TEXT;
BEGIN
    SELECT proowner INTO v_bootstrap
      FROM pg_catalog.pg_proc
     WHERE oid = 'chronicler_memory_admin.finalize_interface()'::regprocedure;
    IF v_bootstrap IS NULL OR NOT COALESCE(
        (SELECT rolsuper FROM pg_catalog.pg_roles WHERE oid = v_bootstrap), false
    ) THEN
        RAISE EXCEPTION 'Chronicler memory finalizer is not bootstrap-owned';
    END IF;
    SELECT oid INTO v_owner FROM pg_catalog.pg_roles
     WHERE rolname = 'chronicler_memory_owner'
       AND NOT rolcanlogin AND NOT rolinherit AND NOT rolsuper
       AND NOT rolcreaterole AND NOT rolcreatedb AND NOT rolreplication
       AND NOT rolbypassrls;
    IF v_owner IS NULL OR EXISTS (
        SELECT 1 FROM pg_catalog.pg_auth_members
        WHERE roleid = v_owner OR member = v_owner
    ) THEN
        RAISE EXCEPTION 'Chronicler memory owner role is not membership-free';
    END IF;
    PERFORM chronicler_memory_admin.install_interface();
    IF pg_catalog.to_regclass('public.memory_catalog') IS NULL
       OR pg_catalog.to_regclass('public.entity_graph_edges') IS NULL THEN
        RETURN;
    END IF;

    -- PostgreSQL requires the new owner to have CREATE on each destination
    -- schema while ownership is transferred. The role is NOLOGIN and has no
    -- memberships; remove CREATE immediately after the three fixed transfers.
    EXECUTE 'GRANT CREATE ON SCHEMA chronicler_memory_admin TO chronicler_memory_owner';
    EXECUTE 'GRANT CREATE ON SCHEMA public TO chronicler_memory_owner';
    EXECUTE 'ALTER FUNCTION chronicler_memory_admin.projection_row_visible(uuid, boolean) '
         || 'OWNER TO chronicler_memory_owner';
    EXECUTE 'ALTER FUNCTION public.chronicler_catalog_row_visible(uuid) '
         || 'OWNER TO chronicler_memory_owner';
    EXECUTE 'ALTER FUNCTION public.chronicler_graph_row_visible(uuid) '
         || 'OWNER TO chronicler_memory_owner';
    EXECUTE 'REVOKE CREATE ON SCHEMA chronicler_memory_admin FROM chronicler_memory_owner';
    EXECUTE 'REVOKE CREATE ON SCHEMA public FROM chronicler_memory_owner';
    EXECUTE 'REVOKE ALL ON FUNCTION chronicler_memory_admin.projection_row_visible(uuid, boolean) FROM PUBLIC';
    EXECUTE 'REVOKE ALL ON FUNCTION public.chronicler_catalog_row_visible(uuid) FROM PUBLIC';
    EXECUTE 'REVOKE ALL ON FUNCTION public.chronicler_graph_row_visible(uuid) FROM PUBLIC';
    EXECUTE 'REVOKE ALL ON FUNCTION public.guard_chronicler_catalog_identity() FROM PUBLIC';
    EXECUTE 'REVOKE ALL ON FUNCTION public.guard_chronicler_graph_identity() FROM PUBLIC';
    EXECUTE 'GRANT USAGE ON SCHEMA chronicler_memory_admin TO chronicler_memory_owner';
    EXECUTE 'GRANT USAGE ON SCHEMA public TO chronicler_memory_owner';
    EXECUTE 'REVOKE ALL ON public.memory_catalog FROM chronicler_memory_owner';
    EXECUTE 'REVOKE ALL ON public.entity_graph_edges FROM chronicler_memory_owner';
    EXECUTE 'GRANT SELECT (id, source_schema, source_table, source_id) '
         || 'ON public.memory_catalog TO chronicler_memory_owner';
    EXECUTE 'GRANT SELECT (id, source_schema, source_table, source_id) '
         || 'ON public.entity_graph_edges TO chronicler_memory_owner';

    IF pg_catalog.to_regclass('chronicler_mem.facts') IS NOT NULL THEN
        EXECUTE 'GRANT USAGE ON SCHEMA chronicler_mem TO chronicler_memory_owner';
        EXECUTE 'REVOKE ALL ON chronicler_mem.facts FROM chronicler_memory_owner';
        EXECUTE 'GRANT SELECT (id, source_butler, predicate, content_authority, validity, '
             || 'invalid_at, subject, tags, metadata) ON chronicler_mem.facts '
             || 'TO chronicler_memory_owner';
    END IF;
    IF pg_catalog.to_regclass('chronicler.episodes') IS NOT NULL
       AND pg_catalog.to_regclass('chronicler.v_episodes_corrected') IS NOT NULL
       AND pg_catalog.to_regclass('chronicler.daily_repair_control') IS NOT NULL
       AND pg_catalog.to_regclass('chronicler.daily_repair_days') IS NOT NULL
       AND pg_catalog.to_regclass('chronicler.daily_repair_fact_dispositions') IS NOT NULL
       AND pg_catalog.to_regclass('chronicler.daily_repair_source_redactions') IS NOT NULL
       AND pg_catalog.to_regclass('chronicler.daily_repair_retention_spans') IS NOT NULL THEN
        EXECUTE 'GRANT USAGE ON SCHEMA chronicler TO chronicler_memory_owner';
        EXECUTE 'REVOKE ALL ON chronicler.episodes FROM chronicler_memory_owner';
        EXECUTE 'REVOKE ALL ON chronicler.v_episodes_corrected FROM chronicler_memory_owner';
        EXECUTE 'REVOKE ALL ON chronicler.daily_repair_control FROM chronicler_memory_owner';
        EXECUTE 'REVOKE ALL ON chronicler.daily_repair_days FROM chronicler_memory_owner';
        EXECUTE 'REVOKE ALL ON chronicler.daily_repair_fact_dispositions FROM chronicler_memory_owner';
        EXECUTE 'REVOKE ALL ON chronicler.daily_repair_source_redactions FROM chronicler_memory_owner';
        EXECUTE 'REVOKE ALL ON chronicler.daily_repair_retention_spans FROM chronicler_memory_owner';
        EXECUTE 'GRANT SELECT (id, start_at, end_at, privacy, retention_days, tombstone_at) '
             || 'ON chronicler.episodes TO chronicler_memory_owner';
        EXECUTE 'GRANT SELECT (id, start_at, end_at, privacy, retention_days, tombstone_at) '
             || 'ON chronicler.v_episodes_corrected TO chronicler_memory_owner';
        EXECUTE 'GRANT SELECT (singleton, timezone, closed_through, replay_epoch, replay_ack, blocked_reason) '
             || 'ON chronicler.daily_repair_control TO chronicler_memory_owner';
        EXECUTE 'GRANT SELECT (local_date, facts_pending) '
             || 'ON chronicler.daily_repair_days TO chronicler_memory_owner';
        EXECUTE 'GRANT SELECT (fact_id, local_date, generation, disposition, redacted) '
             || 'ON chronicler.daily_repair_fact_dispositions TO chronicler_memory_owner';
        EXECUTE 'GRANT SELECT (source_id) '
             || 'ON chronicler.daily_repair_source_redactions TO chronicler_memory_owner';
        EXECUTE 'GRANT SELECT (last_date, cursor_date) '
             || 'ON chronicler.daily_repair_retention_spans TO chronicler_memory_owner';
    END IF;

    FOR v_role IN SELECT rolname::text FROM pg_catalog.pg_roles
                   WHERE rolname <> 'chronicler_memory_owner' LOOP
        EXECUTE pg_catalog.format(
            'REVOKE ALL ON FUNCTION chronicler_memory_admin.projection_row_visible(uuid, boolean) FROM %I',
            v_role
        );
        EXECUTE pg_catalog.format(
            'REVOKE ALL ON FUNCTION public.guard_chronicler_catalog_identity() FROM %I', v_role
        );
        EXECUTE pg_catalog.format(
            'REVOKE ALL ON FUNCTION public.guard_chronicler_graph_identity() FROM %I', v_role
        );
        EXECUTE pg_catalog.format(
            'REVOKE ALL ON FUNCTION public.chronicler_catalog_row_visible(uuid) FROM %I',
            v_role
        );
        EXECUTE pg_catalog.format(
            'REVOKE ALL ON FUNCTION public.chronicler_graph_row_visible(uuid) FROM %I',
            v_role
        );
    END LOOP;
    FOREACH v_role IN ARRAY ARRAY[
        'butler_chronicler_rw', 'butler_concierge_rw', 'butler_education_rw',
        'butler_finance_rw', 'butler_general_rw', 'butler_health_rw', 'butler_home_rw',
        'butler_lifestyle_rw', 'butler_messenger_rw', 'butler_qa_rw',
        'butler_relationship_rw', 'butler_switchboard_rw', 'butler_travel_rw'
    ] LOOP
        IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = v_role) THEN
            EXECUTE pg_catalog.format(
                'GRANT EXECUTE ON FUNCTION public.chronicler_catalog_row_visible(uuid) TO %I',
                v_role
            );
            EXECUTE pg_catalog.format(
                'GRANT EXECUTE ON FUNCTION public.chronicler_graph_row_visible(uuid) TO %I',
                v_role
            );
        END IF;
    END LOOP;
END
$chronicler_finalize$;
REVOKE ALL ON FUNCTION chronicler_memory_admin.finalize_interface() FROM PUBLIC;
DO $chronicler_migration_grant$
DECLARE
    v_migration_role NAME := COALESCE(
        NULLIF(current_setting('butlers.connecting_user', true), ''), 'butlers'
    )::name;
BEGIN
    EXECUTE pg_catalog.format(
        'GRANT USAGE ON SCHEMA chronicler_memory_admin TO %I', v_migration_role
    );
    EXECUTE pg_catalog.format(
        'GRANT EXECUTE ON FUNCTION chronicler_memory_admin.finalize_interface() TO %I',
        v_migration_role
    );
END
$chronicler_migration_grant$;
DO $chronicler_memory_replay$
BEGIN
    IF pg_catalog.to_regclass('public.memory_catalog') IS NOT NULL
       AND pg_catalog.to_regclass('public.entity_graph_edges') IS NOT NULL THEN
        PERFORM chronicler_memory_admin.finalize_interface();
    END IF;
END
$chronicler_memory_replay$;

-- RFC 0039 D4/D9 PRIMARY prerequisites only. CNPG owns the five identities
-- and the projection database. Ordinary local/restore callers without them keep
-- their existing behavior; this block never creates/normalizes those roles.
DO $public_mcp_primary$
DECLARE
    migration_role name := COALESCE(
        NULLIF(current_setting('butlers.connecting_user', true), ''), 'butlers'
    )::name;
    migration_oid oid;
    relation_name text;
    relation_oid oid;
    expected_columns text[];
    actual_columns text[];
    expected_checks text[];
    actual_checks text[];
    runtime_role text;
    item record;
    attribute record;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_database WHERE datname='butlers_public')
       OR (SELECT count(*) FROM pg_roles WHERE rolname IN (
           'butlers_projection_publisher', 'mcp_projection_owner', 'mcp_public_ro',
           'mcp_proposals_reader', 'mcp_subscription_owner')) <> 5 THEN
        RETURN;
    END IF;
    -- PUBLIC_MCP_PUBLISHER_SECURITY_BEGIN
IF NOT EXISTS (SELECT 1 FROM pg_authid WHERE
        rolname='butlers_projection_publisher'
              AND rolcanlogin AND rolreplication AND NOT rolinherit
              AND NOT rolsuper AND NOT rolcreatedb AND NOT rolcreaterole
              AND NOT rolbypassrls AND rolpassword IS NULL) THEN
    RAISE EXCEPTION 'public MCP publisher attributes/credential refused';
END IF;
IF EXISTS (SELECT 1 FROM pg_auth_members m JOIN pg_roles r
           ON r.oid IN (m.roleid, m.member)
           WHERE r.rolname='butlers_projection_publisher') THEN
    RAISE EXCEPTION 'public MCP publisher membership refused';
END IF;
IF EXISTS (SELECT 1 FROM pg_hba_file_rules WHERE error IS NOT NULL)
   OR EXISTS (SELECT 1 FROM pg_ident_file_mappings WHERE error IS NOT
        NULL) THEN
    RAISE EXCEPTION 'public MCP authentication configuration refused';
END IF;
IF (SELECT count(*) FROM pg_ident_file_mappings WHERE
        map_name='local')<>2
   OR NOT EXISTS (SELECT 1 FROM pg_ident_file_mappings WHERE
        map_name='local'
                  AND sys_name='postgres' AND pg_username='postgres')
   OR NOT EXISTS (SELECT 1 FROM pg_ident_file_mappings WHERE
        map_name='local'
                  AND sys_name='postgres' AND
        pg_username='butlers_projection_publisher')
        THEN
    RAISE EXCEPTION 'public MCP local peer map refused';
END IF;
IF (SELECT count(*) FROM pg_hba_file_rules WHERE type='local'
    AND database=ARRAY['all'] AND user_name=ARRAY['all']
    AND auth_method='peer' AND options=ARRAY['map=local'])<>1 THEN
    RAISE EXCEPTION 'public MCP local peer rule refused';
END IF;
IF NOT EXISTS (SELECT 1 FROM pg_hba_file_rules WHERE type='host'
               AND database=ARRAY['all'] AND
        user_name=ARRAY['butlers_projection_publisher']
               AND address='all' AND auth_method='reject') THEN
    RAISE EXCEPTION 'public MCP publisher TCP rejection missing';
END IF;
IF EXISTS (
    SELECT 1 FROM pg_hba_file_rules h
    WHERE (h.user_name && ARRAY['all', 'butlers_projection_publisher']
           OR EXISTS (SELECT 1 FROM unnest(h.user_name) u WHERE u LIKE
        '+%' OR u LIKE '/%'))
      AND (
        'replication'=ANY(h.database)
        OR (h.type='local' AND NOT (h.database=ARRAY['all']
              AND h.user_name=ARRAY['all'] AND h.auth_method='peer'
              AND h.options=ARRAY['map=local']))
        OR (h.type<>'local' AND h.auth_method<>'reject'
            AND h.rule_number < (SELECT min(rule_number) FROM
        pg_hba_file_rules
                 WHERE type='host' AND database=ARRAY['all']
                   AND user_name=ARRAY['butlers_projection_publisher']
                   AND address='all' AND auth_method='reject'))
      )
) THEN
    RAISE EXCEPTION
        'public MCP publisher alternate authentication refused';
END IF;
    -- PUBLIC_MCP_PUBLISHER_SECURITY_END
    SELECT oid INTO STRICT migration_oid FROM pg_roles WHERE rolname=migration_role;
    IF EXISTS (SELECT 1 FROM pg_namespace WHERE nspname='mcp_surface'
               AND nspowner<>migration_oid) THEN
        RAISE EXCEPTION 'public MCP metadata schema has an unsupported owner';
    END IF;
    EXECUTE format('CREATE SCHEMA IF NOT EXISTS mcp_surface AUTHORIZATION %I', migration_role);
    -- No source reader role or public default privileges apply in this namespace.
    IF to_regclass('mcp_surface.controls') IS NULL THEN
        CREATE TABLE mcp_surface.controls (
            domain text PRIMARY KEY CHECK (domain IN (
                'all','knowledge','travel','relationship','time','finance','health','proposals')),
            state text NOT NULL CHECK (state IN ('enabled','disabled')),
            changed_at timestamptz NOT NULL DEFAULT now(),
            changed_by text NOT NULL DEFAULT 'system'
        );
        EXECUTE format('ALTER TABLE mcp_surface.controls OWNER TO %I', migration_role);
    END IF;
    IF to_regclass('mcp_surface.manifest_state') IS NULL THEN
        CREATE TABLE mcp_surface.manifest_state (
            digest text PRIMARY KEY CHECK (digest ~ '^[a-f0-9]{64}$')
        );
        CREATE UNIQUE INDEX manifest_state_singleton ON mcp_surface.manifest_state ((true));
        EXECUTE format('ALTER TABLE mcp_surface.manifest_state OWNER TO %I', migration_role);
    END IF;
    FOREACH relation_name IN ARRAY ARRAY['controls','manifest_state'] LOOP
        relation_oid := to_regclass(format('mcp_surface.%I',relation_name));
        IF NOT EXISTS (SELECT 1 FROM pg_class WHERE oid=relation_oid
                       AND relkind='r' AND relowner=migration_oid) THEN
            RAISE EXCEPTION 'public MCP metadata relation % has an unsupported owner/shape', relation_name;
        END IF;
        -- The actor of the last change (bu-y66o00.9). Private: it is not in the projection
        -- manifest, so it never replicates. Added to the owner's own table only.
        IF relation_name='controls' THEN
            ALTER TABLE mcp_surface.controls
                ADD COLUMN IF NOT EXISTS changed_by text NOT NULL DEFAULT 'system';
        END IF;
        expected_columns := CASE relation_name WHEN 'controls' THEN
            ARRAY['domain:text:true','state:text:true','changed_at:timestamp with time zone:true',
                      'changed_by:text:true']
            ELSE ARRAY['digest:text:true'] END;
        SELECT array_agg(attname||':'||format_type(atttypid,atttypmod)||':'||attnotnull ORDER BY attnum)
          INTO actual_columns FROM pg_attribute WHERE attrelid=relation_oid
          AND attnum>0 AND NOT attisdropped;
        IF actual_columns IS DISTINCT FROM expected_columns
           OR (SELECT count(*) FROM pg_constraint WHERE conrelid=relation_oid AND contype='p')<>1
           OR NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid=relation_oid AND contype='p'
                          AND conkey=ARRAY[1]::smallint[]) THEN
            RAISE EXCEPTION 'public MCP metadata relation % has an unsupported shape', relation_name;
        END IF;
        IF EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid=relation_oid
                   AND attnum>0 AND NOT attisdropped AND attgenerated<>'') THEN
            RAISE EXCEPTION 'public MCP metadata relation % has generated columns',relation_name;
        END IF;
        expected_checks := CASE relation_name WHEN 'controls' THEN ARRAY[
            'CHECK ((domain = ANY (ARRAY[''all''::text, ''knowledge''::text, ''travel''::text, ''relationship''::text, ''time''::text, ''finance''::text, ''health''::text, ''proposals''::text])))',
            'CHECK ((state = ANY (ARRAY[''enabled''::text, ''disabled''::text])))'
        ] ELSE ARRAY['CHECK ((digest ~ ''^[a-f0-9]{64}$''::text))'] END;
        SELECT array_agg(pg_get_constraintdef(oid) ORDER BY pg_get_constraintdef(oid))
          INTO actual_checks FROM pg_constraint WHERE conrelid=relation_oid AND contype='c'
          AND convalidated AND NOT connoinherit;
        IF actual_checks IS DISTINCT FROM expected_checks
           OR (SELECT count(*) FROM pg_constraint WHERE conrelid=relation_oid AND contype='c')
              <>cardinality(expected_checks) THEN
            RAISE EXCEPTION 'public MCP metadata relation % has unsupported checks',relation_name;
        END IF;
        IF relation_name='manifest_state' AND NOT EXISTS (
            SELECT 1 FROM pg_index WHERE indrelid=relation_oid AND indisunique
            AND indisvalid AND indimmediate AND indpred IS NULL
            AND pg_get_expr(indexprs,indrelid)='true'
        ) THEN
            RAISE EXCEPTION 'public MCP manifest state lacks singleton identity';
        END IF;
        -- Refuse unrecognized grants instead of silently taking over a foreign interface.
        IF EXISTS (SELECT 1 FROM pg_class c, LATERAL aclexplode(c.relacl) a
                   WHERE c.oid=relation_oid AND a.grantee<>migration_oid
                   AND NOT (a.grantee='butlers_projection_publisher'::regrole
                            AND a.privilege_type='SELECT' AND NOT a.is_grantable)
                   AND a.grantee<>0 AND a.grantee NOT IN (
                       SELECT oid FROM pg_roles WHERE rolname LIKE 'butler\_%\_rw' ESCAPE '\'
                       OR rolname='connector_writer')) THEN
            RAISE EXCEPTION 'public MCP metadata relation % has an unsupported ACL', relation_name;
        END IF;
        IF EXISTS (SELECT 1 FROM pg_attribute c,LATERAL aclexplode(c.attacl) a
                   WHERE c.attrelid=relation_oid AND a.grantee<>migration_oid
                   AND a.grantee<>0 AND a.grantee NOT IN (
                       SELECT oid FROM pg_roles WHERE rolname LIKE 'butler\_%\_rw' ESCAPE '\'
                       OR rolname='connector_writer')) THEN
            RAISE EXCEPTION 'public MCP metadata relation % has an unsupported column ACL',relation_name;
        END IF;
        EXECUTE format('REVOKE ALL ON mcp_surface.%I FROM PUBLIC',relation_name);
        EXECUTE format('REVOKE ALL (%s) ON mcp_surface.%I FROM PUBLIC',
            CASE relation_name WHEN 'controls' THEN 'domain,state,changed_at,changed_by' ELSE 'digest' END,
            relation_name);
        FOR runtime_role IN SELECT rolname FROM pg_roles
            WHERE rolname LIKE 'butler\_%\_rw' ESCAPE '\' OR rolname='connector_writer' LOOP
            EXECUTE format('REVOKE ALL ON mcp_surface.%I FROM %I',relation_name,runtime_role);
            EXECUTE format('REVOKE ALL (%s) ON mcp_surface.%I FROM %I',
                CASE relation_name WHEN 'controls' THEN 'domain,state,changed_at,changed_by' ELSE 'digest' END,
                relation_name,runtime_role);
        END LOOP;
    END LOOP;
    IF EXISTS (SELECT 1 FROM pg_namespace n, LATERAL aclexplode(n.nspacl) a
               WHERE n.nspname='mcp_surface' AND a.grantee<>migration_oid
               AND NOT (a.grantee='butlers_projection_publisher'::regrole
                        AND a.privilege_type='USAGE' AND NOT a.is_grantable)
               AND a.grantee<>0 AND a.grantee NOT IN (
                   SELECT oid FROM pg_roles WHERE rolname LIKE 'butler\_%\_rw' ESCAPE '\'
                   OR rolname='connector_writer')) THEN
        RAISE EXCEPTION 'public MCP metadata schema has an unsupported ACL';
    END IF;
    REVOKE ALL ON SCHEMA mcp_surface FROM PUBLIC;
    FOR runtime_role IN SELECT rolname FROM pg_roles
        WHERE rolname LIKE 'butler\_%\_rw' ESCAPE '\' OR rolname='connector_writer' LOOP
        EXECUTE format('REVOKE ALL ON SCHEMA mcp_surface FROM %I',runtime_role);
    END LOOP;
    GRANT USAGE ON SCHEMA mcp_surface TO butler_relationship_rw;
    GRANT SELECT ON mcp_surface.controls TO butler_relationship_rw;
    INSERT INTO mcp_surface.controls(domain,state)
        SELECT domain,'enabled' FROM unnest(ARRAY[
            'all','knowledge','travel','relationship','time','finance','health','proposals']) domain
        ON CONFLICT DO NOTHING;
    -- PUBLIC_MCP_PUBLISHER_GRANTS_BEGIN
GRANT CONNECT ON DATABASE butlers TO butlers_projection_publisher;
FOR item IN SELECT nspname FROM pg_namespace
    WHERE left(nspname, 3)<>'pg_' AND nspname<>'information_schema' LOOP
    EXECUTE
        format('REVOKE ALL ON SCHEMA %I FROM butlers_projection_publisher',
        item.nspname);
    EXECUTE

        format('REVOKE ALL ON ALL SEQUENCES IN SCHEMA %I FROM butlers_projection_publisher',
        item.nspname);
END LOOP;
FOR item IN SELECT n.nspname, c.relname FROM pg_class c JOIN pg_namespace
        n ON
        n.oid=c.relnamespace
    WHERE left(n.nspname, 3)<>'pg_' AND n.nspname<>'information_schema'
      AND c.relkind IN ('r', 'p', 'v', 'm', 'f') LOOP
    EXECUTE
        format('REVOKE ALL ON TABLE %I.%I FROM butlers_projection_publisher',
                   item.nspname, item.relname);
    FOR attribute IN SELECT attname FROM pg_attribute
        WHERE attrelid=format('%I.%I', item.nspname,
        item.relname)::regclass
          AND attnum>0 AND NOT attisdropped LOOP
        EXECUTE
        format('REVOKE ALL (%I) ON TABLE %I.%I FROM butlers_projection_publisher',

                       attribute.attname, item.nspname, item.relname);
    END LOOP;
END LOOP;
FOR item IN SELECT DISTINCT schemaname FROM pg_publication_tables
             WHERE pubname='butlers_public_v1' LOOP
    EXECUTE

        format('GRANT USAGE ON SCHEMA %I TO butlers_projection_publisher',
        item.schemaname);
END LOOP;
FOR item IN SELECT schemaname, tablename FROM pg_publication_tables
             WHERE pubname='butlers_public_v1' LOOP
    EXECUTE
        format('GRANT SELECT ON TABLE %I.%I TO butlers_projection_publisher',
                   item.schemaname, item.tablename);
END LOOP;
    -- PUBLIC_MCP_PUBLISHER_GRANTS_END
    ALTER ROLE mcp_public_ro SET statement_timeout='2s';
    EXECUTE format('GRANT CREATE ON DATABASE %I TO %I',current_database(),migration_role);
END
$public_mcp_primary$;

-- ── Dark perception representation: privileged, fixed, no live grants ─────
-- Dedicated service identities are deliberately NOT members of domain/LLM
-- roles or the migration login. Host provisioning and .21 activation are separate.
DO $perception_stage$
DECLARE r text; owner_oid oid; bootstrap_oid oid;
BEGIN
    SELECT oid INTO bootstrap_oid FROM pg_catalog.pg_roles WHERE rolname=current_user;
    IF NOT (SELECT rolsuper FROM pg_catalog.pg_roles WHERE oid=bootstrap_oid) THEN
        RAISE EXCEPTION 'perception bootstrap requires privileged installer';
    END IF;
    FOREACH r IN ARRAY ARRAY['perception_owner','perception_owner_reader',
        'perception_availability_reader','perception_dots_writer','perception_context_writer',
        'perception_health_writer','perception_expect_writer','perception_sensing_writer',
        'perception_attention_writer','perception_retention'] LOOP
        IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname=r) THEN
            EXECUTE format('CREATE ROLE %I NOLOGIN NOINHERIT NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION',r);
        END IF;
        IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname=r AND
            ((r='perception_owner' AND rolcanlogin) OR rolinherit OR rolsuper OR rolbypassrls OR rolcreatedb
             OR rolcreaterole OR rolreplication)) THEN
            RAISE EXCEPTION 'unsafe perception service role';
        END IF;
        -- No ambient member may SET ROLE into a trusted writer/reader/owner.
        -- Authentication provisioning is a separate named deployment action.
        IF EXISTS (SELECT 1 FROM pg_catalog.pg_auth_members m JOIN pg_catalog.pg_roles p
            ON p.oid=m.roleid OR p.oid=m.member WHERE p.rolname=r) THEN
            RAISE EXCEPTION 'perception role membership is not permitted';
        END IF;
        EXECUTE format('REVOKE CREATE ON SCHEMA public FROM %I',r);
        EXECUTE format('GRANT USAGE ON SCHEMA public TO %I',r);
    END LOOP;
    IF to_regnamespace('perception_admin') IS NULL THEN
        EXECUTE format('CREATE SCHEMA perception_admin AUTHORIZATION %I',current_user);
    END IF;
    IF (SELECT nspowner FROM pg_catalog.pg_namespace WHERE nspname='perception_admin')
        <>bootstrap_oid THEN RAISE EXCEPTION 'untrusted perception installer schema'; END IF;
END $perception_stage$;
REVOKE ALL ON SCHEMA perception_admin FROM PUBLIC;
DO $perception_admin_ownership$
DECLARE
    v_bootstrap_owner oid;
    v_table_owner oid;
BEGIN
    SELECT nspowner INTO v_bootstrap_owner FROM pg_namespace
    WHERE nspname='perception_admin';
    SELECT admin_table.relowner INTO v_table_owner
    FROM pg_class AS admin_table
    JOIN pg_namespace AS admin_schema ON admin_schema.oid=admin_table.relnamespace
    WHERE admin_schema.nspname='perception_admin'
      AND admin_table.relname='bootstrap_configuration'
      AND admin_table.relkind='r';
    IF v_table_owner IS NOT NULL AND v_table_owner<>v_bootstrap_owner THEN
        RAISE EXCEPTION 'perception bootstrap configuration is not owned by the bootstrap role';
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_proc AS admin_function
        JOIN pg_namespace AS admin_schema ON admin_schema.oid=admin_function.pronamespace
        WHERE admin_schema.nspname='perception_admin'
          AND admin_function.proname IN ('install_interface','finalize_interface','rollback_interface')
          AND admin_function.pronargs=0
          AND admin_function.proowner<>v_bootstrap_owner
    ) THEN
        RAISE EXCEPTION 'perception admin interface function is not owned by the bootstrap role';
    END IF;
END $perception_admin_ownership$;
CREATE TABLE IF NOT EXISTS perception_admin.bootstrap_configuration (
    singleton boolean PRIMARY KEY CHECK(singleton), migration_role name NOT NULL,
    bootstrap_role name NOT NULL
);
REVOKE ALL ON perception_admin.bootstrap_configuration FROM PUBLIC;
INSERT INTO perception_admin.bootstrap_configuration
VALUES(true,COALESCE(NULLIF(current_setting('butlers.connecting_user',true),''),'butlers'),current_user)
ON CONFLICT(singleton) DO UPDATE SET bootstrap_role=excluded.bootstrap_role;

-- A replay naming a different login must not re-point the pin silently; the opt-in
-- rotation (butlers.rotate_migration_role_from) already moved it before this point.
DO $pin_perception_admin$
BEGIN
    IF EXISTS (
        SELECT FROM perception_admin.bootstrap_configuration
        WHERE singleton
          AND migration_role <> COALESCE(
              NULLIF(current_setting('butlers.connecting_user', true), ''), 'butlers')::name
    ) THEN
        RAISE EXCEPTION 'perception_admin bootstrap configuration differs';
    END IF;
END
$pin_perception_admin$;

CREATE OR REPLACE FUNCTION perception_admin.install_interface() RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp
AS $perception_install$
DECLARE t text; table_oid oid; f regprocedure; r text; v_role name; v_oid oid; v_backup_owner oid; dep text;
BEGIN
    IF to_regnamespace('perception_private') IS NULL THEN
        CREATE SCHEMA perception_private AUTHORIZATION perception_owner;
    ELSIF (SELECT nspowner FROM pg_namespace WHERE nspname='perception_private')
        <> 'perception_owner'::regrole THEN
        RAISE EXCEPTION 'untrusted perception private schema';
    END IF;
    REVOKE ALL ON SCHEMA perception_private FROM PUBLIC;
    FOREACH t IN ARRAY ARRAY['public.situation_slots','public.owner_modes','public.timeline',
        'public.perception_conditions','public.perception_suppressions',
        'perception_private.kinds','perception_private.sources','perception_private.source_refs','perception_private.suppression_refs','perception_private.receipts'] LOOP
        table_oid:=to_regclass(t);
        IF table_oid IS NOT NULL AND (SELECT relowner FROM pg_class WHERE oid=table_oid)
            <> 'perception_owner'::regrole THEN
            RAISE EXCEPTION 'untrusted preexisting perception table';
        END IF;
    END LOOP;
    -- system.dep changed from a bare state string to {state,cause,observed_at}.
    -- Nothing is converted: a slot or event still holding the old shape needs
    -- forward remediation, never a silent rewrite of immutable history.
    IF to_regclass('public.situation_slots') IS NOT NULL AND to_regclass('public.timeline') IS NOT NULL THEN
        IF EXISTS (SELECT 1 FROM public.situation_slots WHERE kind='system.dep'
                AND jsonb_typeof(typed_value)='string')
            OR EXISTS (SELECT 1 FROM public.timeline WHERE kind='system.dep'
                AND (jsonb_typeof(typed_value)='string' OR jsonb_typeof(to_value)='string'
                    OR jsonb_typeof(from_value)='string')) THEN
            RAISE EXCEPTION 'legacy system.dep values require forward remediation';
        END IF;
    END IF;
    CREATE TABLE IF NOT EXISTS perception_private.kinds (
        kind text PRIMARY KEY, schema_version integer NOT NULL CHECK(schema_version=1),
        owning_domain text NOT NULL, writer_role name NOT NULL,
        primitive text NOT NULL CHECK(primitive IN ('product','set','enum')),
        field_schema jsonb NOT NULL, categories text[] NOT NULL,
        read_visibility text NOT NULL,
        freshness_policy jsonb NOT NULL DEFAULT
            '{"profile":"required","until":"min(original_evidence_expiry,observed_at+source_max_age,effective_end)"}'
    );
    INSERT INTO perception_private.kinds(kind,schema_version,owning_domain,writer_role,
        primitive,field_schema,categories,read_visibility) VALUES
        ('owner.place',1,'home','perception_dots_writer','product',
         '{"presence":["inside","outside"],"place_ref":"uuid|null","locality_ref":"uuid|null"}',
         ARRAY['location'],'owner_only'),
        ('owner.activity',1,'general','perception_context_writer','set',
         '{"max":8,"enum":["traveling","sleeping","meeting","focused","exercising","sick","socializing","commuting"]}',
         ARRAY['routine','health'],'private_domain'),
        ('owner.clock',1,'general','perception_context_writer','product',
         '{"zone":"IANA","basis":["phone","owner","home","utc_fallback","owner_confirmed_booking"],"evidence_ref":"uuid"}',
         ARRAY['location','routine'],'private_domain'),
        ('system.dep',1,'general','perception_health_writer','product',
         '{"state":["available","degraded","blind","down","held","unconfigured"],"cause":["oauth_revoked","credential_missing","provider_unavailable","domain_unreachable","signal_unmeasurable","policy_held","not_configured","unknown"],"observed_at":"UTC"}',
         ARRAY[]::text[],'filtered_health'),
        ('expect.window',1,'chronicler','perception_expect_writer','product',
         '{"start":"UTC","end":"UTC","deviation":["pending","within","missed"],"expectation_kind":"registered_enum"}',
         ARRAY['routine'],'private_domain'),
        ('home.sensing',1,'home','perception_sensing_writer','enum',
         '["available","degraded","unavailable"]',ARRAY[]::text[],'private_domain'),
        ('owner.mode',1,'general','perception_context_writer','set',
         '{"max":8,"enum":["asleep","travel","house_unattended","sick","focus","hosting","holiday","emergency"]}',
         ARRAY['routine','health','location'],'owner_only'),
        ('owner.suppression',1,'general','perception_attention_writer','product',
         '{"active":"boolean","record_ref":"versioned_DND_receipt|null"}',
         ARRAY['routine'],'availability_only')
    ON CONFLICT(kind) DO UPDATE SET schema_version=excluded.schema_version,
        owning_domain=excluded.owning_domain,writer_role=excluded.writer_role,
        primitive=excluded.primitive,field_schema=excluded.field_schema,
        categories=excluded.categories,read_visibility=excluded.read_visibility;

    -- Configuration is privileged source custody, never a tool/role registration API.
    CREATE TABLE IF NOT EXISTS perception_private.sources (
        source text PRIMARY KEY CHECK(octet_length(source) BETWEEN 1 AND 128),
        writer name NOT NULL,
        kind text NOT NULL REFERENCES perception_private.kinds(kind) CHECK(kind IN ('owner.place','owner.activity','owner.clock',
            'system.dep','expect.window','home.sensing','owner.mode','owner.suppression')),
        subjects uuid[] NOT NULL DEFAULT '{}', null_subject boolean NOT NULL DEFAULT false,
        max_age_seconds integer CHECK(max_age_seconds>0 AND max_age_seconds<=34560000),
        expectation_kinds text[] NOT NULL DEFAULT '{}',
        evidence_sources text[] NOT NULL DEFAULT '{}'
    );
    CREATE TABLE IF NOT EXISTS perception_private.source_refs (
        id uuid NOT NULL, source text NOT NULL REFERENCES perception_private.sources(source),
        ref_type text NOT NULL CHECK(ref_type IN ('place','locality','suppression',
            'expectation_kind','routine','dependency','sensing_group','principal','evidence')),
        read_alias text CHECK(read_alias IS NULL OR (ref_type='dependency'
            AND read_alias ~ '^[a-z][a-z0-9_.-]{0,127}$')),
        PRIMARY KEY(id,source,ref_type), UNIQUE(source,read_alias)
    );
    CREATE TABLE IF NOT EXISTS perception_private.suppression_refs (
        id uuid PRIMARY KEY REFERENCES public.dnd_generation_mutations(mutation_id),
        source text NOT NULL REFERENCES perception_private.sources(source)
    );
    INSERT INTO perception_private.sources(source,writer,kind) VALUES
        ('home.dots','perception_dots_writer','owner.place'),
        ('context.activity','perception_context_writer','owner.activity'),
        ('context.clock','perception_context_writer','owner.clock'),
        ('context.mode','perception_context_writer','owner.mode'),
        ('health.dependencies','perception_health_writer','system.dep'),
        ('chronicler.expectations','perception_expect_writer','expect.window'),
        ('home.sensing','perception_sensing_writer','home.sensing'),
        ('attention.suppression','perception_attention_writer','owner.suppression')
    ON CONFLICT(source) DO NOTHING;
    -- The capability-health reducer (RFC 0038 S6, bu-dhloi1.14) is the named
    -- producer owner of health.dependencies, so its profile is activated here:
    -- finite 900s freshness, one subject and one evidence reference per declared
    -- dependency (butlers.core.capability_dependencies). The block runs while the
    -- profile is unconfigured, or is already this installer's own (evidence source
    -- capability_health), so a newly declared dependency is registered by re-running
    -- the installer. A profile an operator configured otherwise is never touched,
    -- and a configured freshness maximum is kept.
    IF EXISTS (SELECT 1 FROM perception_private.sources WHERE source='health.dependencies'
            AND (max_age_seconds IS NULL OR evidence_sources=ARRAY['capability_health'])) THEN
        FOREACH dep IN ARRAY ARRAY['conditions','google','home_assistant','owntracks','spotify','steam','telegram'] LOOP
            INSERT INTO perception_private.source_refs(id,source,ref_type,read_alias) VALUES
                (public.uuid_generate_v5('fbb3d862-d597-5afb-b727-949f3a0e8829','dependency:'||dep),
                    'health.dependencies','dependency',dep),
                (public.uuid_generate_v5('fbb3d862-d597-5afb-b727-949f3a0e8829','evidence:'||dep),
                    'health.dependencies','evidence',NULL)
            ON CONFLICT DO NOTHING;
        END LOOP;
        UPDATE perception_private.sources SET max_age_seconds=COALESCE(max_age_seconds,900),
            subjects=ARRAY(SELECT public.uuid_generate_v5('fbb3d862-d597-5afb-b727-949f3a0e8829','dependency:'||d)
                FROM unnest(ARRAY['conditions','google','home_assistant','owntracks','spotify','steam','telegram']) d),
            evidence_sources=ARRAY['capability_health']
        WHERE source='health.dependencies'
            AND (max_age_seconds IS NULL OR evidence_sources=ARRAY['capability_health']);
    END IF;
    -- Every other profile and its subject/source references stay unconfigured/dark
    -- until its named producer owner has a verified finite profile.
    CREATE TABLE IF NOT EXISTS public.situation_slots (
        id uuid PRIMARY KEY, kind text NOT NULL REFERENCES perception_private.kinds(kind), subject_entity uuid,
        state text NOT NULL CHECK(state IN ('known','unknown','unmeasurable','unconfigured')),
        typed_value jsonb, source text NOT NULL, observed_at timestamptz NOT NULL,
        fresh_until timestamptz NOT NULL, evidence_refs jsonb NOT NULL, labels jsonb NOT NULL,
        generation bigint NOT NULL CHECK(generation>0), writer name NOT NULL,
        created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        UNIQUE NULLS NOT DISTINCT(kind,subject_entity),
        CHECK((state='known')=(typed_value IS NOT NULL)), CHECK(isfinite(observed_at)),
        CHECK(isfinite(fresh_until)), CHECK(kind<>'owner.mode')
    );
    -- Modes have one versioned projection, never a second situation-slot copy.
    CREATE TABLE IF NOT EXISTS public.owner_modes (
        LIKE public.situation_slots INCLUDING DEFAULTS INCLUDING CONSTRAINTS,
        effective_span jsonb NOT NULL, cause uuid NOT NULL
    );
    -- LIKE copies the exclusion CHECK above; replace only this new table's check.
    ALTER TABLE public.owner_modes DROP CONSTRAINT IF EXISTS situation_slots_kind_check;
    ALTER TABLE public.owner_modes DROP CONSTRAINT IF EXISTS owner_modes_kind_check;
    ALTER TABLE public.owner_modes ADD CONSTRAINT owner_modes_kind_check CHECK(kind='owner.mode');
    CREATE UNIQUE INDEX IF NOT EXISTS owner_modes_identity ON public.owner_modes
        (kind,subject_entity) NULLS NOT DISTINCT;
    CREATE UNIQUE INDEX IF NOT EXISTS owner_modes_id ON public.owner_modes(id);
    CREATE TABLE IF NOT EXISTS public.timeline (
        id uuid PRIMARY KEY, source text NOT NULL, event_key text NOT NULL,
        digest text NOT NULL, kind text NOT NULL REFERENCES perception_private.kinds(kind), subject_entity uuid,
        class text NOT NULL CHECK(class IN ('transition','record','occurrence','point')),
        operation text NOT NULL CHECK(operation IN ('assert','retract')),
        retracts_event_id uuid REFERENCES public.timeline(id),
        at timestamptz NOT NULL CHECK(isfinite(at)),
        confirmed_at timestamptz NOT NULL CHECK(isfinite(confirmed_at) AND confirmed_at>=at),
        late boolean NOT NULL, effective_span jsonb NOT NULL, observed_at timestamptz NOT NULL,
        zone text, lived_date date, measures jsonb NOT NULL DEFAULT '{}',
        typed_value jsonb, from_state text, to_state text, from_value jsonb, to_value jsonb,
        evidence_refs jsonb NOT NULL, labels jsonb NOT NULL, generation bigint NOT NULL,
        writer name NOT NULL, created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        UNIQUE(source,event_key), UNIQUE(id,kind,subject_entity), UNIQUE(retracts_event_id),
        FOREIGN KEY(retracts_event_id,kind,subject_entity) REFERENCES public.timeline(id,kind,subject_entity),
        CHECK(late=(confirmed_at-at>interval '15 minutes')),
        CHECK((operation='assert' AND retracts_event_id IS NULL) OR
              (operation='retract' AND retracts_event_id IS NOT NULL AND class='record')),
        CHECK((class='transition' AND from_state IN ('known','unknown','unmeasurable','unconfigured')
              AND to_state IN ('known','unknown','unmeasurable','unconfigured')
              AND (from_state='known')=(from_value IS NOT NULL)
              AND (to_state='known')=(to_value IS NOT NULL)) OR
              (class<>'transition' AND from_state IS NULL AND to_state IS NULL
               AND from_value IS NULL AND to_value IS NULL)),
        CHECK(operation<>'retract' OR typed_value IS NULL)
    );
    CREATE TABLE IF NOT EXISTS perception_private.receipts (
        event_id uuid PRIMARY KEY REFERENCES public.timeline(id), digest text NOT NULL,
        receipt jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT clock_timestamp()
    );
    CREATE TABLE IF NOT EXISTS public.perception_conditions (
        id uuid PRIMARY KEY, kind text NOT NULL REFERENCES perception_private.kinds(kind), subject_entity uuid, goal_ref uuid,
        predicate jsonb NOT NULL, source_boundary jsonb NOT NULL, source text NOT NULL, digest text NOT NULL,
        starts_at timestamptz NOT NULL, expires_at timestamptz NOT NULL,
        generation bigint NOT NULL CHECK(generation>0), evidence_refs jsonb NOT NULL,
        labels jsonb NOT NULL, state text NOT NULL CHECK(state IN ('open','fired','expired','cancelled')),
        CHECK(isfinite(starts_at) AND isfinite(expires_at) AND starts_at<expires_at),
        created_at timestamptz NOT NULL DEFAULT clock_timestamp()
    );
    CREATE TABLE IF NOT EXISTS public.perception_suppressions (
        LIKE public.perception_conditions INCLUDING ALL,
        authority_ref uuid NOT NULL
    );

    -- Guard source tables and the complete append-only audit even from an
    -- accidental future broad GRANT. Definer-only FORCE RLS is the boundary.
    FOREACH t IN ARRAY ARRAY['public.situation_slots','public.owner_modes','public.timeline',
        'public.perception_conditions','public.perception_suppressions',
        'perception_private.kinds','perception_private.sources','perception_private.source_refs','perception_private.suppression_refs','perception_private.receipts'] LOOP
        EXECUTE format('ALTER TABLE %s OWNER TO perception_owner',t);
        EXECUTE format('ALTER TABLE %s ENABLE ROW LEVEL SECURITY',t);
        EXECUTE format('ALTER TABLE %s FORCE ROW LEVEL SECURITY',t);
        EXECUTE format('DROP POLICY IF EXISTS perception_owner_only ON %s',t);
        EXECUTE format('CREATE POLICY perception_owner_only ON %s USING '
            '(current_user=''perception_owner'') WITH CHECK(current_user=''perception_owner'')',t);
        EXECUTE format('REVOKE ALL ON %s FROM PUBLIC',t);
        FOR r IN SELECT rolname FROM pg_roles WHERE oid IN (
            SELECT grantee FROM aclexplode(COALESCE((SELECT relacl FROM pg_class
                WHERE oid=t::regclass),acldefault('r','perception_owner'::regrole))))
            AND rolname<>current_user AND rolname<>'perception_owner' LOOP
            EXECUTE format('REVOKE ALL ON %s FROM %I',t,r);
        END LOOP;
    END LOOP;
    CREATE OR REPLACE FUNCTION perception_private.canonical_json(v jsonb) RETURNS text
    LANGUAGE plpgsql IMMUTABLE SET search_path=pg_catalog,pg_temp AS $canon$
    DECLARE result text;
    BEGIN
        IF jsonb_typeof(v)='object' THEN
            SELECT '{'||COALESCE(string_agg(to_jsonb(key)::text||':'||
                perception_private.canonical_json(value),',' ORDER BY key COLLATE "C"),'')||'}'
                INTO result FROM jsonb_each(v);
        ELSIF jsonb_typeof(v)='array' THEN
            SELECT '['||COALESCE(string_agg(perception_private.canonical_json(value),','
                ORDER BY ord),'')||']' INTO result FROM jsonb_array_elements(v) WITH ORDINALITY a(value,ord);
        ELSE result:=v::text; END IF;
        RETURN result;
    END $canon$;

    CREATE OR REPLACE FUNCTION perception_private.instant(v jsonb) RETURNS timestamptz
    LANGUAGE plpgsql IMMUTABLE SET search_path=pg_catalog,pg_temp AS $instant$
    DECLARE result timestamptz;
    BEGIN
        IF v IS NULL OR jsonb_typeof(v)<>'string' OR (v#>>'{}')!~'(Z|[+]00:00)$' THEN
            RAISE EXCEPTION 'finite UTC instant required' USING ERRCODE='22023';
        END IF;
        result:=(v#>>'{}')::timestamptz;
        IF NOT isfinite(result) THEN RAISE EXCEPTION 'finite UTC instant required' USING ERRCODE='22023'; END IF;
        RETURN result;
    END $instant$;

    CREATE OR REPLACE FUNCTION perception_private.valid_value(k text,v jsonb,s text) RETURNS boolean
    LANGUAGE plpgsql STABLE SET search_path=pg_catalog,pg_temp AS $typed$
    DECLARE names text[]; x jsonb; ref_key text;
    BEGIN
        IF k='owner.place' THEN
            names:=ARRAY['presence','place_ref','locality_ref'];
            IF NOT COALESCE(v->>'presence' IN ('inside','outside'),false) THEN RETURN false; END IF;
            FOREACH ref_key IN ARRAY ARRAY['place_ref','locality_ref'] LOOP
                IF v->ref_key<>'null'::jsonb AND NOT EXISTS (
                    SELECT 1 FROM perception_private.source_refs WHERE id=(v->>ref_key)::uuid
                    AND source=s AND ref_type=CASE ref_key WHEN 'place_ref' THEN 'place' ELSE 'locality' END
                ) THEN RETURN false; END IF;
            END LOOP;
        ELSIF k IN ('owner.activity','owner.mode') THEN
            IF jsonb_typeof(v)<>'array' OR jsonb_array_length(v)>8 THEN RETURN false; END IF;
            IF (SELECT count(*)<>count(DISTINCT value) FROM jsonb_array_elements(v)) THEN RETURN false; END IF;
            FOR x IN SELECT value FROM jsonb_array_elements(v) LOOP
                IF jsonb_typeof(x)<>'string' OR (k='owner.activity' AND x#>>'{}' NOT IN
                    ('traveling','sleeping','meeting','focused','exercising','sick','socializing','commuting'))
                    OR (k='owner.mode' AND x#>>'{}' NOT IN
                    ('asleep','travel','house_unattended','sick','focus','hosting','holiday','emergency')) THEN
                    RETURN false;
                END IF;
            END LOOP;
            RETURN true;
        ELSIF k='owner.clock' THEN
            names:=ARRAY['zone','basis','evidence_ref'];
            IF NOT COALESCE(v->>'basis' IN ('phone','owner','home','utc_fallback','owner_confirmed_booking'),false)
                OR NOT EXISTS (SELECT 1 FROM pg_timezone_names WHERE name=v->>'zone')
                OR NOT EXISTS (SELECT 1 FROM perception_private.source_refs WHERE id=(v->>'evidence_ref')::uuid
                    AND source=s AND ref_type='evidence') THEN RETURN false; END IF;
        ELSIF k='expect.window' THEN
            names:=ARRAY['start','end','deviation','expectation_kind'];
            IF NOT COALESCE(v->>'deviation' IN ('pending','within','missed'),false)
                OR perception_private.instant(v->'start')>=perception_private.instant(v->'end')
                OR jsonb_typeof(v->'expectation_kind')<>'string'
                OR NOT EXISTS (SELECT 1 FROM perception_private.sources
                    WHERE source=s AND v->>'expectation_kind'=ANY(expectation_kinds)) THEN
                RETURN false;
            END IF;
        ELSIF k='owner.suppression' THEN
            names:=ARRAY['active','record_ref'];
            IF jsonb_typeof(v->'active')<>'boolean' OR (v->>'active')::boolean AND v->'record_ref'='null'::jsonb THEN
                RETURN false;
            END IF;
            IF v->'record_ref'<>'null'::jsonb AND NOT EXISTS (SELECT 1 FROM perception_private.suppression_refs
                WHERE id=(v->>'record_ref')::uuid AND source=s) THEN RETURN false; END IF;
        ELSIF k='system.dep' THEN
            names:=ARRAY['state','cause','observed_at'];
            IF NOT COALESCE(v->>'state' IN ('available','degraded','blind','down','held','unconfigured'),false)
                OR NOT (v ? 'cause') OR NOT (v ? 'observed_at') THEN RETURN false; END IF;
            -- An available dependency has no cause; every other state names one of the closed eight.
            IF v->>'state'='available' THEN
                IF v->'cause'<>'null'::jsonb THEN RETURN false; END IF;
            ELSIF jsonb_typeof(v->'cause') IS DISTINCT FROM 'string' OR v->>'cause' NOT IN
                ('oauth_revoked','credential_missing','provider_unavailable','domain_unreachable',
                 'signal_unmeasurable','policy_held','not_configured','unknown') THEN
                RETURN false;
            END IF;
            PERFORM perception_private.instant(v->'observed_at');
        ELSIF k='home.sensing' THEN
            RETURN jsonb_typeof(v)='string' AND v#>>'{}' IN ('available','degraded','unavailable');
        ELSE RETURN false;
        END IF;
        RETURN jsonb_typeof(v)='object' AND v-names='{}'::jsonb
            AND (SELECT count(*) FROM jsonb_object_keys(v))=cardinality(names);
    END $typed$;

    CREATE OR REPLACE FUNCTION perception_private.immutable_event() RETURNS trigger
    LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $immutable$
    DECLARE sanctioned boolean:=false;
    BEGIN
        -- The one sanctioned delete: public.perception_purge_place_history, running as its
        -- owner with its transaction-local marker, on an owner.place row past the 400-day
        -- history horizon. Everything else, for every role, still refuses.
        IF TG_OP='DELETE' AND current_user='perception_owner'
            AND COALESCE(current_setting('perception.purge',true),'')='on' THEN
            IF TG_TABLE_NAME='timeline' THEN
                sanctioned:=OLD.kind='owner.place' AND OLD.at<clock_timestamp()-interval '400 days';
            ELSIF TG_TABLE_NAME='receipts' THEN
                SELECT EXISTS (SELECT 1 FROM public.timeline t WHERE t.id=OLD.event_id
                    AND t.kind='owner.place' AND t.at<clock_timestamp()-interval '400 days')
                    INTO sanctioned;
            END IF;
        END IF;
        IF sanctioned THEN RETURN OLD; END IF;
        RAISE EXCEPTION 'perception history is immutable' USING ERRCODE='23514';
    END $immutable$;
    DROP TRIGGER IF EXISTS perception_history_immutable ON public.timeline;
    CREATE TRIGGER perception_history_immutable BEFORE UPDATE OR DELETE ON public.timeline
        FOR EACH ROW EXECUTE FUNCTION perception_private.immutable_event();
    DROP TRIGGER IF EXISTS perception_receipt_immutable ON perception_private.receipts;
    CREATE TRIGGER perception_receipt_immutable BEFORE UPDATE OR DELETE ON perception_private.receipts
        FOR EACH ROW EXECUTE FUNCTION perception_private.immutable_event();

    CREATE OR REPLACE FUNCTION public.perception_write(b jsonb) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $write$
    DECLARE
        actor name:=COALESCE(NULLIF(current_setting('role',true),'none'),session_user)::name;
        profile perception_private.sources%ROWTYPE; old record; target public.timeline%ROWTYPE;
        prior perception_private.receipts%ROWTYPE; eid uuid; rid uuid; tid uuid;
        s text; k text; subj uuid; gen bigint; stamp timestamptz; observed timestamptz;
        confirmed timestamptz; fresh timestamptz; start_at timestamptz; end_at timestamptz;
        e jsonb; labels jsonb; result jsonb; body_digest text; historical boolean;
        fields text[]:=ARRAY['version','kind','subject','source','event_key','expected_generation',
            'state','observed_at','effective_span','typed_value_or_ref','evidence_refs','labels',
            'at','confirmed_at','retracts_event_id'];
    BEGIN
        IF jsonb_typeof(b)<>'object' OR b-fields<>'{}'::jsonb
            OR (SELECT count(*) FROM jsonb_object_keys(b))<>cardinality(fields)
            OR b->>'version' IS DISTINCT FROM '1' OR jsonb_typeof(b->'version')<>'number' THEN
            RAISE EXCEPTION 'closed perception request required' USING ERRCODE='22023';
        END IF;
        s:=b->>'source'; k:=b->>'kind'; subj:=(b->>'subject')::uuid;
        SELECT * INTO profile FROM perception_private.sources WHERE source=s AND kind=k;
        IF NOT FOUND OR actor<>profile.writer OR profile.max_age_seconds IS NULL
            OR actor<>(SELECT writer_role FROM perception_private.kinds WHERE kind=k) THEN
            RAISE EXCEPTION 'perception source authority/profile required' USING ERRCODE='42501';
        END IF;
        IF subj IS NULL AND NOT profile.null_subject OR subj IS NOT NULL AND NOT subj=ANY(profile.subjects) THEN
            RAISE EXCEPTION 'perception subject not registered' USING ERRCODE='42501';
        END IF;
        IF k LIKE 'owner.%' AND NOT EXISTS (SELECT 1 FROM public.entities
            WHERE id=subj AND 'owner'=ANY(roles)) THEN
            RAISE EXCEPTION 'actual owner subject required' USING ERRCODE='42501';
        END IF;
        IF octet_length(b->>'event_key') NOT BETWEEN 1 AND 256
            OR jsonb_typeof(b->'event_key')<>'string'
            OR jsonb_typeof(b->'expected_generation')<>'number'
            OR b->>'expected_generation'!~'^[0-9]+$' THEN
            RAISE EXCEPTION 'invalid event identity/generation' USING ERRCODE='22023';
        END IF;
        gen:=(b->>'expected_generation')::bigint;
        IF gen<0 OR gen=9223372036854775807 THEN RAISE EXCEPTION 'generation overflow' USING ERRCODE='22023'; END IF;
        IF b->>'state' NOT IN ('known','unknown','unmeasurable','unconfigured')
            OR ((b->>'state'='known') AND NOT COALESCE(perception_private.valid_value(k,b->'typed_value_or_ref',s),false))
            OR (b->>'state'<>'known' AND b->'typed_value_or_ref'<>'null'::jsonb) THEN
            RAISE EXCEPTION 'invalid typed perception value/state' USING ERRCODE='22023';
        END IF;
        stamp:=perception_private.instant(b->'at'); observed:=perception_private.instant(b->'observed_at');
        confirmed:=perception_private.instant(b->'confirmed_at');
        start_at:=perception_private.instant(b->'effective_span'->'start');
        end_at:=perception_private.instant(b->'effective_span'->'end');
        IF confirmed<stamp OR observed>confirmed OR start_at>stamp OR end_at<=stamp
            OR (b->'effective_span')-ARRAY['start','end']<>'{}'::jsonb THEN
            RAISE EXCEPTION 'invalid perception interval' USING ERRCODE='22023';
        END IF;
        fresh:=least(end_at,observed+make_interval(secs=>profile.max_age_seconds));
        IF jsonb_typeof(b->'evidence_refs')<>'array' OR jsonb_array_length(b->'evidence_refs') NOT BETWEEN 1 AND 32
            OR (SELECT count(*)<>count(DISTINCT value->>'ref') FROM jsonb_array_elements(b->'evidence_refs')) THEN
            RAISE EXCEPTION 'bounded unique evidence required' USING ERRCODE='22023';
        END IF;
        FOR e IN SELECT value FROM jsonb_array_elements(b->'evidence_refs') LOOP
            IF jsonb_typeof(e)<>'object' OR e-ARRAY['ref','source','expires_at']<>'{}'::jsonb
                OR NOT COALESCE(e->>'source'=ANY(profile.evidence_sources),false)
                OR NOT EXISTS (SELECT 1 FROM perception_private.source_refs
                    WHERE id=(e->>'ref')::uuid AND source=s AND ref_type='evidence') THEN
                RAISE EXCEPTION 'unregistered evidence' USING ERRCODE='22023';
            END IF;
            fresh:=least(fresh,perception_private.instant(e->'expires_at'));
        END LOOP;
        labels:=b->'labels';
        IF jsonb_typeof(labels)<>'object' OR NOT labels ?& ARRAY['version','label_instr','label_data','label_sens'] OR labels->>'version' IS DISTINCT FROM '1' OR jsonb_typeof(labels->'version')<>'number'
            OR labels-ARRAY['version','label_instr','label_data','label_sens']<>'{}'::jsonb THEN
            RAISE EXCEPTION 'closed labels required' USING ERRCODE='22023';
        END IF;
        FOREACH s IN ARRAY ARRAY['label_instr','label_data','label_sens'] LOOP
            IF jsonb_typeof(labels->s) IS DISTINCT FROM 'array' OR jsonb_array_length(labels->s)>32
                OR (SELECT count(*)<>count(DISTINCT value) FROM jsonb_array_elements(labels->s)) THEN
                RAISE EXCEPTION 'invalid labels' USING ERRCODE='22023';
            END IF;
            FOR e IN SELECT value FROM jsonb_array_elements(labels->s) LOOP
                IF jsonb_typeof(e)<>'string' OR
                    (s='label_sens' AND e#>>'{}' NOT IN
                    ('health','finance','location','routine','relationship_notes','credentials')) OR
                    (s<>'label_sens' AND e<>'"world"'::jsonb AND NOT EXISTS (
                        SELECT 1 FROM perception_private.source_refs WHERE id=(e#>>'{}')::uuid
                        AND source=profile.source AND ref_type='principal')) THEN
                    RAISE EXCEPTION 'unresolved label principal/category' USING ERRCODE='22023';
                END IF;
            END LOOP;
        END LOOP;
        -- Until .6 activation there is no caller-authoritative label downgrade:
        -- preserve resolved refs while joining unknown world and all six categories.
        labels:=jsonb_build_object('version',1,
            'label_instr',(SELECT jsonb_agg(x ORDER BY x) FROM
                (SELECT DISTINCT value AS x FROM jsonb_array_elements((labels->'label_instr')||'["world"]'::jsonb)) q),
            'label_data',(SELECT jsonb_agg(x ORDER BY x) FROM
                (SELECT DISTINCT value AS x FROM jsonb_array_elements((labels->'label_data')||'["world"]'::jsonb)) q),
            'label_sens','["credentials","finance","health","location","relationship_notes","routine"]'::jsonb);
        s:=profile.source;
        eid:=public.uuid_generate_v5('e90a74c8-7ccd-5de7-b5f8-c82bc75e0c32',
            perception_private.canonical_json(jsonb_build_array('perception-event-v1',s,b->>'event_key')));
        body_digest:=encode(sha256(convert_to(perception_private.canonical_json(b),'UTF8')),'hex');
        -- One ordered transaction serializer covers absent-slot creation, replay
        -- and CAS. There is no second producer/retraction lock protocol.
        PERFORM pg_advisory_xact_lock(hashtextextended('perception:'||k||':'||COALESCE(subj::text,'null'),0));
        SELECT * INTO prior FROM perception_private.receipts WHERE event_id=eid;
        IF FOUND THEN
            IF prior.digest<>body_digest THEN RAISE EXCEPTION 'changed perception replay' USING ERRCODE='23514'; END IF;
            RETURN prior.receipt;
        END IF;
        tid:=(b->>'retracts_event_id')::uuid;
        IF tid IS NOT NULL THEN
            SELECT * INTO target FROM public.timeline WHERE id=tid;
            IF NOT FOUND OR k<>'owner.place' OR target.kind<>k
                OR target.subject_entity IS DISTINCT FROM subj OR target.source<>s OR target.writer<>actor
                OR target.class<>'transition' OR target.operation<>'assert'
                OR target.from_state IS DISTINCT FROM 'known' OR target.to_state IS DISTINCT FROM 'known'
                OR target.from_value->>'presence' IS DISTINCT FROM 'inside'
                OR target.to_value->>'presence' IS DISTINCT FROM 'outside'
                OR b->>'state' IS DISTINCT FROM 'known'
                OR b->'typed_value_or_ref'->>'presence' IS DISTINCT FROM 'inside'
                OR stamp<=target.at OR stamp-target.at>interval '10 minutes'
                OR EXISTS (SELECT 1 FROM public.timeline WHERE retracts_event_id=tid) THEN
                RAISE EXCEPTION 'unearned perception retraction' USING ERRCODE='23514';
            END IF;
        END IF;
        IF k='owner.mode' THEN
            SELECT state,typed_value,observed_at,generation INTO old FROM public.owner_modes
                WHERE kind=k AND subject_entity IS NOT DISTINCT FROM subj FOR UPDATE;
        ELSE
            SELECT state,typed_value,observed_at,generation INTO old FROM public.situation_slots
                WHERE kind=k AND subject_entity IS NOT DISTINCT FROM subj FOR UPDATE;
        END IF;
        IF gen<>COALESCE(old.generation,0) THEN
            RETURN jsonb_build_object('status','conflict','generation',COALESCE(old.generation,0));
        END IF;
        historical:=(old.observed_at IS NOT NULL AND observed<old.observed_at) OR
            stamp<COALESCE((SELECT max(at) FROM public.timeline WHERE kind=k
                AND subject_entity IS NOT DISTINCT FROM subj AND class='transition'),stamp);
        IF NOT historical THEN
            IF k='owner.mode' THEN
                INSERT INTO public.owner_modes(id,kind,subject_entity,state,typed_value,source,observed_at,
                    fresh_until,evidence_refs,labels,generation,writer,effective_span,cause)
                VALUES(public.uuid_generate_v5(eid,'slot'),k,subj,b->>'state',NULLIF(b->'typed_value_or_ref','null'),s,
                    observed,fresh,b->'evidence_refs',labels,gen+1,actor,b->'effective_span',eid)
                ON CONFLICT(kind,subject_entity) DO UPDATE SET state=excluded.state,typed_value=excluded.typed_value,
                    source=excluded.source,observed_at=excluded.observed_at,fresh_until=excluded.fresh_until,
                    evidence_refs=excluded.evidence_refs,labels=excluded.labels,generation=excluded.generation,
                    writer=excluded.writer,effective_span=excluded.effective_span,cause=excluded.cause;
            ELSE
                INSERT INTO public.situation_slots(id,kind,subject_entity,state,typed_value,source,observed_at,
                    fresh_until,evidence_refs,labels,generation,writer)
                VALUES(public.uuid_generate_v5(eid,'slot'),k,subj,b->>'state',NULLIF(b->'typed_value_or_ref','null'),s,
                    observed,fresh,b->'evidence_refs',labels,gen+1,actor)
                ON CONFLICT(kind,subject_entity) DO UPDATE SET state=excluded.state,typed_value=excluded.typed_value,
                    source=excluded.source,observed_at=excluded.observed_at,fresh_until=excluded.fresh_until,
                    evidence_refs=excluded.evidence_refs,labels=excluded.labels,generation=excluded.generation,writer=excluded.writer;
            END IF;
        END IF;
        INSERT INTO public.timeline(id,source,event_key,digest,kind,subject_entity,class,operation,at,confirmed_at,
            late,effective_span,observed_at,typed_value,from_state,to_state,from_value,to_value,evidence_refs,labels,generation,writer,
            zone,lived_date)
        VALUES(eid,s,b->>'event_key',body_digest,k,subj,CASE WHEN historical THEN 'record' ELSE 'transition' END,
            'assert',stamp,confirmed,confirmed-stamp>interval '15 minutes',b->'effective_span',observed,
            NULLIF(b->'typed_value_or_ref','null'),CASE WHEN NOT historical THEN COALESCE(old.state,'unknown') END,
            CASE WHEN NOT historical THEN b->>'state' END,CASE WHEN NOT historical THEN old.typed_value END,
            CASE WHEN NOT historical THEN NULLIF(b->'typed_value_or_ref','null') END,b->'evidence_refs',labels,
            CASE WHEN historical THEN gen ELSE gen+1 END,actor,
            CASE WHEN k='owner.clock' THEN b->'typed_value_or_ref'->>'zone' END,
            CASE WHEN k='owner.clock' THEN (stamp AT TIME ZONE (b->'typed_value_or_ref'->>'zone'))::date END);
        IF tid IS NOT NULL THEN
            rid:=public.uuid_generate_v5('e90a74c8-7ccd-5de7-b5f8-c82bc75e0c32',
                perception_private.canonical_json(jsonb_build_array('perception-event-v1',s,
                    'retract:'||eid::text||':'||tid::text)));
            labels:=labels||jsonb_build_object(
                'label_instr',(SELECT jsonb_agg(x ORDER BY x) FROM (SELECT DISTINCT value x
                    FROM jsonb_array_elements((labels->'label_instr')||(target.labels->'label_instr'))) q),
                'label_data',(SELECT jsonb_agg(x ORDER BY x) FROM (SELECT DISTINCT value x
                    FROM jsonb_array_elements((labels->'label_data')||(target.labels->'label_data'))) q));
            INSERT INTO public.timeline(id,source,event_key,digest,kind,subject_entity,class,operation,retracts_event_id,
                at,confirmed_at,late,effective_span,observed_at,evidence_refs,labels,generation,writer)
            VALUES(rid,s,'retract:'||eid::text||':'||tid::text,body_digest,k,subj,'record','retract',tid,
                stamp,confirmed,confirmed-stamp>interval '15 minutes',b->'effective_span',observed,
                b->'evidence_refs',labels,CASE WHEN historical THEN gen ELSE gen+1 END,actor);
        END IF;
        result:=jsonb_build_object('status',CASE WHEN historical THEN 'historical' ELSE 'committed' END,
            'event_id',eid,'retraction_event_id',rid,'generation',CASE WHEN historical THEN gen ELSE gen+1 END);
        INSERT INTO perception_private.receipts(event_id,digest,receipt) VALUES(eid,body_digest,result);
        IF rid IS NOT NULL THEN
            INSERT INTO perception_private.receipts(event_id,digest,receipt) VALUES(rid,body_digest,result);
        END IF;
        RETURN result;
    END $write$;
    CREATE OR REPLACE FUNCTION public.perception_read(k text,subj uuid,as_of timestamptz) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER STABLE SET search_path=pg_catalog,pg_temp AS $read$
    DECLARE actor name:=COALESCE(NULLIF(current_setting('role',true),'none'),session_user)::name;
        slot record; configured boolean; alias_subject uuid; alias_parts text[]; matches integer;
    BEGIN
        IF actor NOT IN ('perception_owner_reader','perception_availability_reader') THEN
            RAISE EXCEPTION 'perception reader authority required' USING ERRCODE='42501';
        END IF;
        -- Resolve only reads, after caller authority. Alias metadata is
        -- privileged registration on the existing source-reference registry;
        -- neither a suffix nor caller subject creates a dependency/routine.
        IF k IS NULL OR octet_length(k)>256 THEN
            RAISE EXCEPTION 'bounded perception alias required' USING ERRCODE='22023';
        END IF;
        k:=CASE WHEN k IN ('owner.presence','at_home','in_space','away') THEN 'owner.place'
            WHEN k IN ('traveling','sleeping','meeting','focused','exercising','sick','socializing','commuting') THEN 'owner.activity'
            WHEN k='owner_clock' THEN 'owner.clock' WHEN k='dnd' THEN 'owner.suppression' ELSE k END;
        IF k LIKE 'system.dep.%' OR k LIKE 'expect.%' AND k<>'expect.window' THEN
            IF actor<>'perception_owner_reader' THEN
                RAISE EXCEPTION 'private registered alias required' USING ERRCODE='42501';
            END IF;
            IF k LIKE 'system.dep.%' THEN
                SELECT count(*),(array_agg(ref.id))[1] INTO matches,alias_subject
                FROM perception_private.source_refs ref
                JOIN perception_private.sources src ON src.source=ref.source
                WHERE ref.ref_type='dependency' AND src.kind='system.dep'
                    AND src.max_age_seconds IS NOT NULL AND ref.id=ANY(src.subjects)
                    AND (ref.read_alias=substring(k FROM 12) OR ref.id::text=substring(k FROM 12));
                k:='system.dep';
            ELSE
                alias_parts:=regexp_match(k,'^expect\.([^\[\]]+)\[([0-9a-f-]{36})\]$');
                IF alias_parts IS NULL THEN
                    RAISE EXCEPTION 'registered expectation alias required' USING ERRCODE='22023';
                END IF;
                SELECT count(*),(array_agg(ref.id))[1] INTO matches,alias_subject
                FROM perception_private.source_refs ref
                JOIN perception_private.sources src ON src.source=ref.source
                WHERE ref.ref_type='routine' AND src.kind='expect.window'
                    AND src.max_age_seconds IS NOT NULL AND ref.id=ANY(src.subjects)
                    AND ref.id::text=alias_parts[2] AND alias_parts[1]=ANY(src.expectation_kinds);
                k:='expect.window';
            END IF;
            IF matches<>1 OR subj IS NOT NULL AND subj<>alias_subject THEN
                RAISE EXCEPTION 'unambiguous registered perception alias required' USING ERRCODE='22023';
            END IF;
            subj:=alias_subject;
        END IF;
        IF as_of IS NULL OR NOT isfinite(as_of) OR k NOT IN ('owner.place','owner.activity','owner.clock','system.dep',
            'expect.window','home.sensing','owner.mode','owner.suppression') THEN
            RAISE EXCEPTION 'bounded perception read required' USING ERRCODE='22023';
        END IF;
        IF actor='perception_availability_reader' THEN
            -- No detail, source membership or history oracle for exposed readers.
            SELECT fresh_until,observed_at,state,typed_value INTO slot FROM public.situation_slots
                WHERE kind='owner.suppression' AND subject_entity IS NOT DISTINCT FROM subj;
            RETURN jsonb_build_object('state','unknown','availability_reason','detail_restricted',
                'busy_until',CASE WHEN slot.state='known' AND slot.fresh_until>as_of AND slot.observed_at<=as_of
                    AND slot.typed_value->'active'='true'::jsonb THEN slot.fresh_until END);
        END IF;
        SELECT EXISTS(SELECT 1 FROM perception_private.sources WHERE kind=k
            AND max_age_seconds IS NOT NULL AND
            (subj=ANY(subjects) OR subj IS NULL AND null_subject)) INTO configured;
        IF k='owner.mode' THEN
            SELECT * INTO slot FROM public.owner_modes WHERE kind=k AND subject_entity IS NOT DISTINCT FROM subj;
        ELSE
            SELECT * INTO slot FROM public.situation_slots WHERE kind=k AND subject_entity IS NOT DISTINCT FROM subj;
        END IF;
        IF alias_parts IS NOT NULL AND slot.state='known'
            AND slot.typed_value->>'expectation_kind' IS DISTINCT FROM alias_parts[1] THEN
            RAISE EXCEPTION 'expectation alias does not identify this routine value' USING ERRCODE='22023';
        END IF;
        IF slot.id IS NULL THEN
            RETURN jsonb_build_object('state',CASE WHEN configured THEN 'unknown' ELSE 'unconfigured' END,
                'value',NULL,'source',NULL,'age_seconds',NULL,'labels',jsonb_build_object('version',1,
                    'label_instr',jsonb_build_array('world'),'label_data',jsonb_build_array('world'),
                    'label_sens',jsonb_build_array('credentials','finance','health','location','relationship_notes','routine')),
                'availability_reason',CASE WHEN configured THEN 'configured_empty' ELSE 'unconfigured' END);
        END IF;
        RETURN jsonb_build_object('id',slot.id,'kind',k,'subject',subj,
            'state',CASE WHEN NOT configured THEN 'unconfigured' WHEN slot.state='known' AND (slot.fresh_until<=as_of OR slot.observed_at>as_of) THEN 'unknown' ELSE slot.state END,
            'value',CASE WHEN configured AND slot.state='known' AND slot.fresh_until>as_of AND slot.observed_at<=as_of THEN slot.typed_value END,
            'stale_last_value',CASE WHEN slot.state='known' AND (slot.fresh_until<=as_of OR slot.observed_at>as_of) THEN slot.typed_value END,
            'source',slot.source,'observed_at',slot.observed_at,'fresh_until',slot.fresh_until,
            'age_seconds',greatest(0,extract(epoch FROM as_of-slot.observed_at)),
            'labels',slot.labels,'evidence_refs',slot.evidence_refs,'generation',slot.generation,
            'availability_reason',CASE WHEN NOT configured THEN 'unconfigured' WHEN slot.state='known' AND (slot.fresh_until<=as_of OR slot.observed_at>as_of) THEN 'stale'
                WHEN slot.state='unmeasurable' THEN 'all_inputs_unmeasurable'
                WHEN slot.state='unknown' THEN 'unknown_evidence'
                WHEN slot.state='unconfigured' THEN 'unconfigured' ELSE 'confirmed' END);
    END $read$;

    CREATE OR REPLACE FUNCTION public.perception_timeline(
        since timestamptz,until_at timestamptz,k text,subj uuid,before_id uuid,page_size integer,live boolean
    ) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER STABLE
    SET search_path=pg_catalog,pg_temp AS $query$
    DECLARE actor name:=COALESCE(NULLIF(current_setting('role',true),'none'),session_user)::name; result jsonb;
    BEGIN
        IF actor<>'perception_owner_reader' THEN
            RAISE EXCEPTION 'private perception history required' USING ERRCODE='42501';
        END IF;
        IF since IS NULL OR until_at IS NULL OR page_size IS NULL OR NOT isfinite(since) OR NOT isfinite(until_at) OR since>=until_at OR page_size NOT BETWEEN 1 AND 100
            OR live IS NULL OR until_at-since>interval '400 days' THEN
            RAISE EXCEPTION 'bounded perception query required' USING ERRCODE='22023';
        END IF;
        -- The target join is in the SAME statement/snapshot as the page. It is
        -- deliberately independent of the caller's time window and pagination.
        SELECT COALESCE(jsonb_agg(item ORDER BY at DESC,id DESC),'[]'::jsonb) INTO result FROM (
            SELECT e.id,e.at,to_jsonb(e)||jsonb_build_object('retracted',r.id IS NOT NULL,
                'retraction_event_id',r.id) AS item
            FROM public.timeline e LEFT JOIN public.timeline r ON r.retracts_event_id=e.id
            WHERE e.at>=since AND e.at<until_at AND (k IS NULL OR e.kind=k)
                AND (subj IS NULL OR e.subject_entity=subj)
                AND (before_id IS NULL OR (e.at,e.id)<(
                    SELECT c.at,c.id FROM public.timeline c WHERE c.id=before_id))
                AND (NOT live OR (e.class='transition' AND e.operation='assert' AND NOT e.late
                    AND r.id IS NULL AND e.at>=until_at-interval '10 minutes'))
            ORDER BY e.at DESC,e.id DESC LIMIT page_size
        ) q;
        RETURN result;
    END $query$;

    CREATE OR REPLACE FUNCTION public.perception_purge_place_history(batch integer,dry_run boolean)
    RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER
    SET search_path=pg_catalog,pg_temp AS $purge$
    DECLARE actor name:=COALESCE(NULLIF(current_setting('role',true),'none'),session_user)::name;
        cutoff timestamptz:=clock_timestamp()-interval '400 days';
        ids uuid[]; retractions uuid[]; n_events integer; n_retractions integer:=0; n_receipts integer:=0;
    BEGIN
        IF actor<>'perception_retention' THEN
            RAISE EXCEPTION 'perception retention identity required' USING ERRCODE='42501';
        END IF;
        IF batch IS NULL OR batch NOT BETWEEN 1 AND 10000 OR dry_run IS NULL THEN
            RAISE EXCEPTION 'bounded perception retention batch required' USING ERRCODE='22023';
        END IF;
        -- Place transitions strictly older than the 400-day history horizon (the same bound
        -- perception_timeline enforces, on the same column). A retraction younger than the
        -- cutoff keeps its target: the foreign key would refuse the delete anyway.
        -- A dry run changes nothing, so it takes no row locks and cannot block a writer.
        IF dry_run THEN
            SELECT COALESCE(array_agg(q.id),ARRAY[]::uuid[]) INTO ids FROM (
            SELECT e.id FROM public.timeline e
            WHERE e.kind='owner.place' AND e.class='transition' AND e.operation='assert'
                AND e.at<cutoff
                AND NOT EXISTS (SELECT 1 FROM public.timeline r
                    WHERE r.retracts_event_id=e.id AND r.at>=cutoff)
            ORDER BY e.at,e.id LIMIT batch
            ) q;
        ELSE
            SELECT COALESCE(array_agg(q.id),ARRAY[]::uuid[]) INTO ids FROM (
            SELECT e.id FROM public.timeline e
            WHERE e.kind='owner.place' AND e.class='transition' AND e.operation='assert'
                AND e.at<cutoff
                AND NOT EXISTS (SELECT 1 FROM public.timeline r
                    WHERE r.retracts_event_id=e.id AND r.at>=cutoff)
            ORDER BY e.at,e.id LIMIT batch FOR UPDATE OF e
            ) q;
        END IF;
        n_events:=cardinality(ids);
        SELECT COALESCE(array_agg(r.id),ARRAY[]::uuid[]) INTO retractions
            FROM public.timeline r WHERE r.retracts_event_id=ANY(ids);
        IF NOT dry_run AND n_events>0 THEN
            PERFORM set_config('perception.purge','on',true);
            DELETE FROM perception_private.receipts WHERE event_id=ANY(ids||retractions);
            GET DIAGNOSTICS n_receipts=ROW_COUNT;
            DELETE FROM public.timeline WHERE id=ANY(retractions);
            GET DIAGNOSTICS n_retractions=ROW_COUNT;
            DELETE FROM public.timeline WHERE id=ANY(ids);
            GET DIAGNOSTICS n_events=ROW_COUNT;
            PERFORM set_config('perception.purge','off',true);
        ELSIF dry_run THEN
            -- Counted from the same selection the real run deletes.
            n_retractions:=cardinality(retractions);
            SELECT count(*) INTO n_receipts FROM perception_private.receipts
                WHERE event_id=ANY(ids||retractions);
        END IF;
        RETURN jsonb_build_object('dry_run',dry_run,'events',n_events,
            'retractions',n_retractions,'receipts',n_receipts);
    END $purge$;

    CREATE OR REPLACE FUNCTION perception_private.valid_predicate(p jsonb,depth integer DEFAULT 0)
    RETURNS boolean LANGUAGE plpgsql STABLE SET search_path=pg_catalog,pg_temp AS $predicate$
    DECLARE fields text[]; child jsonb;
    BEGIN
        IF depth>2 OR jsonb_typeof(p) IS DISTINCT FROM 'object'
            OR jsonb_typeof(p->'tag') IS DISTINCT FROM 'string'
            OR octet_length(p::text)>8192 THEN RETURN false; END IF;
        CASE p->>'tag'
        WHEN 'all','any' THEN
            IF p-ARRAY['tag','children']<>'{}'::jsonb
                OR jsonb_typeof(p->'children') IS DISTINCT FROM 'array' THEN RETURN false; END IF;
            IF jsonb_array_length(p->'children') NOT BETWEEN 1 AND 16 THEN RETURN false; END IF;
            FOR child IN SELECT value FROM jsonb_array_elements(p->'children') LOOP
                IF NOT COALESCE(perception_private.valid_predicate(child,depth+1),false) THEN RETURN false; END IF;
            END LOOP;
            RETURN true;
        WHEN 'at' THEN
            fields:=ARRAY['tag','instant','zone'];
            PERFORM perception_private.instant(p->'instant');
            IF jsonb_typeof(p->'zone') IS DISTINCT FROM 'string'
                OR NOT EXISTS(SELECT 1 FROM pg_timezone_names WHERE name=p->>'zone') THEN RETURN false; END IF;
        WHEN 'transition' THEN
            fields:=ARRAY['tag','kind','subject','from','to'];
            IF jsonb_typeof(p->'kind') IS DISTINCT FROM 'string'
                OR jsonb_typeof(p->'from') IS DISTINCT FROM 'string'
                OR jsonb_typeof(p->'to') IS DISTINCT FROM 'string'
                OR NOT COALESCE(p->>'kind' IN ('owner.place','owner.activity','owner.clock','system.dep','expect.window',
                'home.sensing','owner.mode','owner.suppression'),false) OR
                NOT COALESCE(p->>'from' IN ('known','unknown','unmeasurable','unconfigured'),false) OR
                NOT COALESCE(p->>'to' IN ('known','unknown','unmeasurable','unconfigured'),false) THEN RETURN false; END IF;
            IF p->'subject' IS DISTINCT FROM 'null'::jsonb THEN
                IF jsonb_typeof(p->'subject') IS DISTINCT FROM 'string' THEN RETURN false; END IF;
                PERFORM (p->>'subject')::uuid;
            END IF;
        WHEN 'decision' THEN
            fields:=ARRAY['tag','subject_id','outcome'];
            IF jsonb_typeof(p->'subject_id') IS DISTINCT FROM 'string'
                OR jsonb_typeof(p->'outcome') IS DISTINCT FROM 'string'
                OR NOT COALESCE(p->>'outcome' IN ('approved','rejected','expired','cancelled'),false) THEN RETURN false; END IF;
            PERFORM (p->>'subject_id')::uuid;
        WHEN 'owner_input' THEN
            fields:=ARRAY['tag','goal_id','binding_ref'];
            IF jsonb_typeof(p->'goal_id') IS DISTINCT FROM 'string'
                OR jsonb_typeof(p->'binding_ref') IS DISTINCT FROM 'string' THEN RETURN false; END IF;
            PERFORM (p->>'goal_id')::uuid;
            PERFORM (p->>'binding_ref')::uuid;
        WHEN 'attendee_response' THEN
            fields:=ARRAY['tag','effect_id','attendee_index','response_in'];
            IF jsonb_typeof(p->'effect_id') IS DISTINCT FROM 'string'
                OR jsonb_typeof(p->'attendee_index') IS DISTINCT FROM 'number'
                OR jsonb_typeof(p->'response_in') IS DISTINCT FROM 'array' THEN RETURN false; END IF;
            IF NOT COALESCE((p->>'effect_id') ~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$',false)
                OR NOT COALESCE((p->>'attendee_index') ~ '^(0|[1-9][0-9]?)$'
                    AND (p->>'attendee_index')::integer BETWEEN 0 AND 49,false) THEN RETURN false; END IF;
            IF jsonb_array_length(p->'response_in') NOT BETWEEN 1 AND 4
                OR EXISTS(SELECT 1 FROM jsonb_array_elements(p->'response_in') entries(value)
                    WHERE jsonb_typeof(value) IS DISTINCT FROM 'string'
                        OR NOT COALESCE((value#>>'{}') IN ('accepted','declined','tentative','cancelled'),false))
                OR (SELECT count(DISTINCT value) FROM jsonb_array_elements(p->'response_in') entries(value))
                    <> jsonb_array_length(p->'response_in') THEN RETURN false; END IF;
        WHEN 'effect_settled' THEN
            fields:=ARRAY['tag','effect_id','status_set'];
            IF jsonb_typeof(p->'effect_id') IS DISTINCT FROM 'string'
                OR jsonb_typeof(p->'status_set') IS DISTINCT FROM 'array' THEN RETURN false; END IF;
            PERFORM (p->>'effect_id')::uuid;
            IF jsonb_array_length(p->'status_set') NOT BETWEEN 1 AND 4
                OR EXISTS(SELECT 1 FROM jsonb_array_elements(p->'status_set') entries(value)
                    WHERE jsonb_typeof(value) IS DISTINCT FROM 'string'
                        OR NOT COALESCE((value#>>'{}') IN ('succeeded','failed','cancelled','unknown'),false)) THEN RETURN false; END IF;
        ELSE RETURN false;
        END CASE;
        RETURN p-fields='{}'::jsonb AND (SELECT count(*) FROM jsonb_object_keys(p))=cardinality(fields);
    END $predicate$;

    CREATE OR REPLACE FUNCTION public.perception_bind(b jsonb) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $binding$
    DECLARE actor name:=COALESCE(NULLIF(current_setting('role',true),'none'),session_user)::name;
        profile perception_private.sources%ROWTYPE; existing record; table_name text;
        labels jsonb; boundary jsonb; e jsonb; id uuid; digest text; starts timestamptz; expires timestamptz;
        fields text[]:=ARRAY['version','id','kind','subject','goal_ref','predicate','source_boundary',
            'source','starts_at','expires_at','evidence_refs','authority_ref'];
    BEGIN
        IF jsonb_typeof(b)<>'object' OR b-fields<>'{}'::jsonb
            OR (SELECT count(*) FROM jsonb_object_keys(b))<>cardinality(fields) OR b->>'version' IS DISTINCT FROM '1' OR jsonb_typeof(b->'version')<>'number'
            OR NOT COALESCE(perception_private.valid_predicate(b->'predicate'),false)
            OR (SELECT count(*) FROM jsonb_path_query(b->'predicate','strict $.** ? (@.tag != "all" && @.tag != "any")'))>16 THEN
            RAISE EXCEPTION 'closed bounded perception binding required' USING ERRCODE='22023';
        END IF;
        SELECT * INTO profile FROM perception_private.sources WHERE source=b->>'source' AND kind=b->>'kind';
        IF NOT FOUND OR actor<>profile.writer OR actor NOT IN ('perception_context_writer','perception_attention_writer')
            OR profile.max_age_seconds IS NULL OR NOT COALESCE((b->>'subject')::uuid=ANY(profile.subjects),false) THEN
            RAISE EXCEPTION 'perception binding authority required' USING ERRCODE='42501';
        END IF;
        boundary:=b->'source_boundary';
        IF jsonb_typeof(boundary) IS DISTINCT FROM 'array' OR jsonb_array_length(boundary) NOT BETWEEN 1 AND 16
            OR EXISTS(SELECT 1 FROM jsonb_array_elements(boundary) entries(value)
                WHERE jsonb_typeof(value) IS DISTINCT FROM 'string'
                    OR NOT COALESCE((value#>>'{}')=ANY(profile.evidence_sources),false)) OR
            jsonb_typeof(b->'evidence_refs')<>'array' OR jsonb_array_length(b->'evidence_refs') NOT BETWEEN 1 AND 32 THEN
            RAISE EXCEPTION 'perception source boundary required' USING ERRCODE='22023';
        END IF;
        FOR e IN SELECT value FROM jsonb_array_elements(b->'evidence_refs') LOOP
            IF NOT EXISTS(SELECT 1 FROM perception_private.source_refs ref
                WHERE ref.id=(e#>>'{}')::uuid AND ref.source=profile.source AND ref.ref_type='evidence') THEN
                RAISE EXCEPTION 'perception binding evidence required' USING ERRCODE='22023';
            END IF;
        END LOOP;
        starts:=perception_private.instant(b->'starts_at'); expires:=perception_private.instant(b->'expires_at');
        IF starts>=expires OR expires-starts>make_interval(secs=>profile.max_age_seconds) THEN
            RAISE EXCEPTION 'finite perception binding interval required' USING ERRCODE='22023';
        END IF;
        IF b->'authority_ref'<>'null'::jsonb AND (actor<>'perception_attention_writer'
            OR NOT EXISTS(SELECT 1 FROM perception_private.suppression_refs ref WHERE ref.id=(b->>'authority_ref')::uuid
                AND ref.source=profile.source)) THEN
            RAISE EXCEPTION 'existing suppression authority required' USING ERRCODE='42501';
        END IF;
        id:=(b->>'id')::uuid; PERFORM (b->>'goal_ref')::uuid;
        digest:=encode(sha256(convert_to(perception_private.canonical_json(b),'UTF8')),'hex');
        table_name:=CASE WHEN b->'authority_ref'='null'::jsonb THEN 'public.perception_conditions'
            ELSE 'public.perception_suppressions' END;
        PERFORM pg_advisory_xact_lock(hashtextextended('perception-binding:'||id::text,0));
        EXECUTE format('SELECT digest FROM %s WHERE id=$1',table_name) INTO existing USING id;
        IF existing.digest IS NOT NULL THEN
            IF existing.digest<>digest THEN RAISE EXCEPTION 'immutable perception binding changed' USING ERRCODE='23514'; END IF;
            RETURN jsonb_build_object('id',id,'generation',1,'state','open');
        END IF;
        labels:=jsonb_build_object('version',1,'label_instr',jsonb_build_array('world'),
            'label_data',jsonb_build_array('world'),'label_sens',jsonb_build_array('credentials','finance',
                'health','location','relationship_notes','routine'));
        IF table_name='public.perception_conditions' THEN
            INSERT INTO public.perception_conditions(id,kind,subject_entity,goal_ref,predicate,source_boundary,source,
                starts_at,expires_at,generation,evidence_refs,labels,state,digest)
            VALUES(id,profile.kind,(b->>'subject')::uuid,(b->>'goal_ref')::uuid,b->'predicate',boundary,profile.source,
                starts,expires,1,b->'evidence_refs',labels,'open',digest);
        ELSE
            INSERT INTO public.perception_suppressions(id,kind,subject_entity,goal_ref,predicate,source_boundary,source,
                starts_at,expires_at,generation,evidence_refs,labels,state,authority_ref,digest)
            VALUES(id,profile.kind,(b->>'subject')::uuid,(b->>'goal_ref')::uuid,b->'predicate',boundary,profile.source,
                starts,expires,1,b->'evidence_refs',labels,'open',(b->>'authority_ref')::uuid,digest);
        END IF;
        RETURN jsonb_build_object('id',id,'generation',1,'state','open');
    END $binding$;

    CREATE OR REPLACE FUNCTION public.perception_registry() RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER STABLE SET search_path=pg_catalog,pg_temp AS $registry$
    BEGIN
        IF COALESCE(NULLIF(current_setting('role',true),'none'),session_user)<>'perception_owner_reader' THEN
            RAISE EXCEPTION 'private perception registry reader required' USING ERRCODE='42501';
        END IF;
        RETURN (SELECT jsonb_agg(to_jsonb(k) ORDER BY kind) FROM perception_private.kinds k);
    END $registry$;

    -- Fixed function allowlist: no grants to domain, connector, model or
    -- migration identities, even when bootstrap re-widens public-table ACLs.
    FOR f IN SELECT p.oid::regprocedure FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
        WHERE n.nspname='perception_private' OR n.nspname='public'
        AND p.proname=ANY(ARRAY['perception_write','perception_read','perception_timeline','perception_bind','perception_registry','perception_purge_place_history']) LOOP
        EXECUTE format('ALTER FUNCTION %s OWNER TO perception_owner',f);
        EXECUTE format('REVOKE ALL ON FUNCTION %s FROM PUBLIC',f);
        FOR r IN SELECT rolname FROM pg_roles WHERE oid IN (
            SELECT grantee FROM aclexplode(COALESCE((SELECT proacl FROM pg_proc
                WHERE oid=f::oid),acldefault('f','perception_owner'::regrole))))
            AND rolname<>current_user AND rolname<>'perception_owner' LOOP
            EXECUTE format('REVOKE ALL ON FUNCTION %s FROM %I',f,r);
        END LOOP;
    END LOOP;
    GRANT EXECUTE ON FUNCTION public.perception_registry() TO perception_owner_reader;
    GRANT EXECUTE ON FUNCTION public.perception_bind(jsonb) TO perception_context_writer,perception_attention_writer;
    GRANT EXECUTE ON FUNCTION public.perception_write(jsonb) TO perception_dots_writer,
        perception_context_writer,perception_health_writer,perception_expect_writer,
        perception_sensing_writer,perception_attention_writer;
    GRANT EXECUTE ON FUNCTION public.perception_read(text,uuid,timestamptz)
        TO perception_owner_reader,perception_availability_reader;
    GRANT EXECUTE ON FUNCTION public.perception_timeline(timestamptz,timestamptz,text,uuid,uuid,integer,boolean)
        TO perception_owner_reader;
    GRANT EXECUTE ON FUNCTION public.perception_purge_place_history(integer,boolean)
        TO perception_retention;


    -- PERCEPTION_BACKUP_BEGIN
    -- Fixed ten-relation companion. The catalog digest is the canonical PG17
    -- installer profile (names/types/defaults/constraints/indexes/policies,
    -- immutable triggers and the closed gateway/helper bodies/ACLs), not data.
    SELECT oid INTO v_backup_owner FROM pg_roles WHERE rolname='perception_owner';
    -- Both roles are inert: NOLOGIN, no memberships either way, no credential.
    -- Granting LOGIN or a membership edge is the owner's activation act.
    FOREACH v_role IN ARRAY ARRAY['butlers_backup_export', 'butlers_backup_restore']::name[] LOOP
        SELECT oid INTO v_oid FROM pg_roles WHERE rolname = v_role;
        IF v_oid IS NULL THEN
            EXECUTE format(
                'CREATE ROLE %I NOLOGIN NOINHERIT NOSUPERUSER NOCREATEROLE NOCREATEDB NOREPLICATION NOBYPASSRLS',
                v_role
            );
        ELSIF NOT EXISTS (
            SELECT 1 FROM pg_roles
            WHERE oid = v_oid
              AND NOT rolcanlogin AND NOT rolinherit AND NOT rolsuper
              AND NOT rolcreaterole AND NOT rolcreatedb AND NOT rolreplication
              AND NOT rolbypassrls
              AND NOT EXISTS (SELECT 1 FROM pg_auth_members
                              WHERE roleid = v_oid OR member = v_oid)
              AND NOT EXISTS (SELECT 1 FROM pg_authid
                              WHERE oid = v_oid AND rolpassword IS NOT NULL)
        ) THEN
            RAISE EXCEPTION 'perception backup role % is untrusted', v_role;
        END IF;
    END LOOP;

    -- Never adopt migration/runtime-owned lookalikes: replacing a function
    -- preserves its ACL, and transferring its owner would elevate those grants.
    -- Correct owner-created objects may be refreshed, with only the fixed
    -- capability grants and no grant options or third-party schema creation.
    IF EXISTS (
        SELECT 1 FROM pg_namespace n
        WHERE n.nspname = 'perception_backup' AND (
            n.nspowner <> v_backup_owner OR EXISTS (
                SELECT 1 FROM aclexplode(COALESCE(n.nspacl, acldefault('n', n.nspowner))) a
                WHERE a.is_grantable OR NOT (
                    a.grantee = v_backup_owner OR
                    (a.grantee IN ('butlers_backup_export'::regrole,
                                   'butlers_backup_restore'::regrole)
                     AND a.privilege_type = 'USAGE')
                )
            )
        )
    ) OR EXISTS (
        SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname = 'perception_backup' AND (
            p.proowner <> v_backup_owner OR NOT (
                (p.proname IN ('export_v1', 'export_schema_v1') AND p.pronargs = 0) OR
                (p.proname = 'restore_v1' AND p.proargtypes = '3802'::oidvector)
            ) OR EXISTS (
                SELECT 1 FROM aclexplode(COALESCE(p.proacl, acldefault('f', p.proowner))) a
                WHERE a.is_grantable OR NOT (
                    a.grantee = v_backup_owner OR
                    (a.grantee = CASE p.proname
                         WHEN 'export_v1' THEN 'butlers_backup_export'::regrole
                         WHEN 'export_schema_v1' THEN 'butlers_backup_export'::regrole
                         WHEN 'restore_v1' THEN 'butlers_backup_restore'::regrole END
                     AND a.privilege_type = 'EXECUTE')
                )
            )
        )
    ) THEN
        RAISE EXCEPTION 'perception backup schema or function authority is untrusted';
    END IF;

    CREATE SCHEMA IF NOT EXISTS perception_backup AUTHORIZATION perception_owner;


    CREATE OR REPLACE FUNCTION perception_private.backup_catalog() RETURNS jsonb
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path=pg_catalog,pg_temp SET row_security=on
    AS $perception_catalog$
WITH tables AS (
 SELECT unnest(ARRAY['perception_private.kinds','perception_private.sources','perception_private.source_refs','perception_private.suppression_refs','public.timeline','perception_private.receipts','public.situation_slots','public.owner_modes','public.perception_conditions','public.perception_suppressions']) AS name
), table_catalog AS (
 SELECT name,jsonb_build_object(
 'owner',pg_get_userbyid(c.relowner),'kind',c.relkind,'rls',c.relrowsecurity,'force',c.relforcerowsecurity,
 'columns',(SELECT jsonb_agg(jsonb_build_array(a.attname,format_type(a.atttypid,a.atttypmod),a.attnotnull,a.attidentity,a.attgenerated,pg_get_expr(d.adbin,d.adrelid)) ORDER BY a.attnum) FROM pg_attribute a LEFT JOIN pg_attrdef d ON d.adrelid=a.attrelid AND d.adnum=a.attnum WHERE a.attrelid=c.oid AND a.attnum>0 AND NOT a.attisdropped),
 'constraints',(SELECT coalesce(jsonb_agg(jsonb_build_array(conname,pg_get_constraintdef(oid)) ORDER BY conname COLLATE "C"),'[]') FROM pg_constraint WHERE conrelid=c.oid),
 'indexes',(SELECT coalesce(jsonb_agg(pg_get_indexdef(indexrelid) ORDER BY pg_get_indexdef(indexrelid) COLLATE "C"),'[]') FROM pg_index WHERE indrelid=c.oid),
 'triggers',(SELECT coalesce(jsonb_agg(pg_get_triggerdef(oid) ORDER BY tgname COLLATE "C"),'[]') FROM pg_trigger WHERE tgrelid=c.oid AND NOT tgisinternal),
 'policies',(SELECT coalesce(jsonb_agg(jsonb_build_array(polname,polcmd,polpermissive,pg_get_expr(polqual,polrelid),pg_get_expr(polwithcheck,polrelid),(SELECT jsonb_agg(CASE WHEN r=0 THEN 'PUBLIC' ELSE pg_get_userbyid(r) END ORDER BY r) FROM unnest(polroles) r)) ORDER BY polname COLLATE "C"),'[]') FROM pg_policy WHERE polrelid=c.oid),
 'acl',(SELECT coalesce(jsonb_agg(jsonb_build_array(CASE WHEN a.grantee=0 THEN 'PUBLIC' ELSE pg_get_userbyid(a.grantee) END,a.privilege_type,a.is_grantable) ORDER BY CASE WHEN a.grantee=0 THEN 'PUBLIC' ELSE pg_get_userbyid(a.grantee) END COLLATE "C",a.privilege_type COLLATE "C"),'[]') FROM aclexplode(coalesce(c.relacl,acldefault('r',c.relowner))) a)
 ) AS value FROM tables t LEFT JOIN pg_class c ON c.oid=to_regclass(t.name)
), functions AS (
 SELECT p.oid,p.oid::regprocedure::text AS name, jsonb_build_object('definition',pg_get_functiondef(p.oid),'owner',pg_get_userbyid(p.proowner),'config',p.proconfig,'acl',(SELECT jsonb_agg(jsonb_build_array(CASE WHEN a.grantee=0 THEN 'PUBLIC' ELSE pg_get_userbyid(a.grantee) END,a.privilege_type,a.is_grantable) ORDER BY CASE WHEN a.grantee=0 THEN 'PUBLIC' ELSE pg_get_userbyid(a.grantee) END COLLATE "C",a.privilege_type COLLATE "C") FROM aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a)) AS value
 FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE (n.nspname='perception_private' AND p.proname<>'backup_catalog') OR n.nspname='public' AND p.proname IN ('perception_write','perception_read','perception_timeline','perception_bind','perception_registry','perception_purge_place_history')
)
SELECT jsonb_build_object('tables',(SELECT jsonb_object_agg(name,value) FROM table_catalog),'functions',(SELECT jsonb_object_agg(name,value) FROM functions));
    $perception_catalog$;
    ALTER FUNCTION perception_private.backup_catalog() OWNER TO perception_owner;
    REVOKE ALL ON FUNCTION perception_private.backup_catalog() FROM PUBLIC;

    CREATE OR REPLACE FUNCTION perception_backup.export_schema_v1() RETURNS SETOF text
    LANGUAGE plpgsql STABLE SECURITY DEFINER
    SET search_path=pg_catalog,pg_temp SET row_security=on
    AS $perception_schema$
    DECLARE relation_name text; relation_oid regclass; item record; columns_sql text;
        role_sql text; catalog jsonb; grant_item record;
        relations text[]:=ARRAY['perception_private.kinds','perception_private.sources','perception_private.source_refs','perception_private.suppression_refs','public.timeline','perception_private.receipts','public.situation_slots','public.owner_modes','public.perception_conditions','public.perception_suppressions'];
    BEGIN
        catalog:=perception_private.backup_catalog();
        -- The pin below is the catalog hash under PostgreSQL 17 (the CI major). It embeds
        -- pg_get_functiondef text, which differs by major version, so a local server of another
        -- major reports a different hash. Recompute on a migrated postgres:17 database with
        -- SELECT encode(sha256(convert_to(perception_private.backup_catalog()::text,'UTF8')),'hex')
        -- run as perception_owner.
        IF encode(sha256(convert_to(catalog::text,'UTF8')),'hex')<>'35fc900115456b33b8dff50627a6159fc3315c99743ffece5a8aed473a31babe'
            OR (SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                WHERE n.nspname='perception_private' AND c.relkind IN ('r','v','m','f','p'))<>5
            OR (SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
                WHERE n.nspname='perception_private')<>6
            OR NOT EXISTS(SELECT 1 FROM pg_namespace WHERE nspname='perception_private'
                AND nspowner='perception_owner'::regrole)
        THEN RAISE EXCEPTION 'perception schema export requires exact canonical catalog'; END IF;
        RETURN NEXT 'CREATE SCHEMA perception_private AUTHORIZATION perception_owner;';
        RETURN NEXT 'REVOKE ALL ON SCHEMA perception_private FROM PUBLIC;';
        FOREACH relation_name IN ARRAY relations LOOP
            relation_oid:=relation_name::regclass;
            SELECT string_agg(format('%I %s%s%s',a.attname,format_type(a.atttypid,a.atttypmod),
                CASE WHEN a.attnotnull THEN ' NOT NULL' ELSE '' END,
                CASE WHEN d.oid IS NULL THEN '' ELSE ' DEFAULT '||pg_get_expr(d.adbin,d.adrelid) END),', ' ORDER BY a.attnum)
            INTO columns_sql FROM pg_attribute a LEFT JOIN pg_attrdef d
                ON d.adrelid=a.attrelid AND d.adnum=a.attnum
            WHERE a.attrelid=relation_oid AND a.attnum>0 AND NOT a.attisdropped;
            RETURN NEXT format('CREATE TABLE %s (%s);',relation_name,columns_sql);
            RETURN NEXT format('ALTER TABLE %s OWNER TO perception_owner;',relation_name);
            -- Owner-only, even when a target has broad ALTER DEFAULT PRIVILEGES.
            RETURN NEXT format($ddl$
DO $perception_acl$
DECLARE a record;
BEGIN
  FOR a IN SELECT DISTINCT x.grantee FROM pg_class c,
      LATERAL aclexplode(coalesce(c.relacl,acldefault('r',c.relowner))) x
      WHERE c.oid=%L::regclass AND x.grantee<>c.relowner LOOP
    EXECUTE format('REVOKE ALL ON TABLE %%s FROM %%s',%L::regclass,
      CASE WHEN a.grantee=0 THEN 'PUBLIC' ELSE quote_ident(pg_get_userbyid(a.grantee)) END);
  END LOOP;
END $perception_acl$;
$ddl$,relation_name,relation_name);
            RETURN NEXT format('GRANT ALL ON TABLE %s TO perception_owner;',relation_name);
        END LOOP;
        -- All tables precede functions and FKs. The ordinary dump has disabled
        -- function-body checking, but this block is independently ordered.
        FOR item IN SELECT p.*,p.oid::regprocedure::text AS signature FROM pg_proc p
            JOIN pg_namespace n ON n.oid=p.pronamespace
            WHERE n.nspname='perception_private' OR n.nspname='public' AND p.proname IN
                ('perception_write','perception_read','perception_timeline','perception_bind','perception_registry','perception_purge_place_history')
            ORDER BY p.oid::regprocedure::text LOOP
            IF item.proowner<>'perception_owner'::regrole THEN
                RAISE EXCEPTION 'perception function owner mismatch'; END IF;
            RETURN NEXT pg_get_functiondef(item.oid)||';';
            RETURN NEXT format('ALTER FUNCTION %s OWNER TO perception_owner;',item.signature);
            RETURN NEXT format('REVOKE ALL ON FUNCTION %s FROM PUBLIC;',item.signature);
            RETURN NEXT format($ddl$
DO $perception_function_acl$
DECLARE a record;
BEGIN
  FOR a IN SELECT DISTINCT x.grantee FROM pg_proc p,
      LATERAL aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) x
      WHERE p.oid=%L::regprocedure AND x.grantee<>p.proowner LOOP
    EXECUTE format('REVOKE ALL ON FUNCTION %%s FROM %%s',%L::regprocedure,
      CASE WHEN a.grantee=0 THEN 'PUBLIC' ELSE quote_ident(pg_get_userbyid(a.grantee)) END);
  END LOOP;
END $perception_function_acl$;
$ddl$,item.signature,item.signature);
            FOR grant_item IN SELECT item.signature AS signature,a.* FROM aclexplode(coalesce(item.proacl,acldefault('f',item.proowner))) a
                WHERE a.grantee<>item.proowner LOOP
                RETURN NEXT format('GRANT %s ON FUNCTION %s TO %I;',grant_item.privilege_type,grant_item.signature,pg_get_userbyid(grant_item.grantee));
            END LOOP;
        END LOOP;
        FOREACH relation_name IN ARRAY relations LOOP
            relation_oid:=relation_name::regclass;
            FOR item IN SELECT conname,pg_get_constraintdef(oid) AS definition FROM pg_constraint
                WHERE conrelid=relation_oid ORDER BY conname LOOP
                RETURN NEXT format('ALTER TABLE %s ADD CONSTRAINT %I %s;',relation_name,item.conname,item.definition);
            END LOOP;
            FOR item IN SELECT pg_get_indexdef(indexrelid) AS definition FROM pg_index i
                WHERE indrelid=relation_oid AND NOT EXISTS(SELECT 1 FROM pg_constraint WHERE conindid=i.indexrelid)
                ORDER BY indexrelid LOOP RETURN NEXT item.definition||';'; END LOOP;
            FOR item IN SELECT pg_get_triggerdef(oid) AS definition FROM pg_trigger
                WHERE tgrelid=relation_oid AND NOT tgisinternal ORDER BY tgname LOOP
                RETURN NEXT item.definition||';'; END LOOP;
            RETURN NEXT format('CREATE POLICY perception_owner_only ON %s USING (current_user=''perception_owner'') WITH CHECK (current_user=''perception_owner'');',relation_name);
            RETURN NEXT format('ALTER TABLE %s ENABLE ROW LEVEL SECURITY;',relation_name);
            RETURN NEXT format('ALTER TABLE %s FORCE ROW LEVEL SECURITY;',relation_name);
        END LOOP;
    END;
    $perception_schema$;

    CREATE OR REPLACE FUNCTION perception_backup.export_v1()
    RETURNS TABLE(ordinal integer,relation_name text,payload jsonb)
    LANGUAGE plpgsql STABLE SECURITY DEFINER
    SET search_path=pg_catalog,pg_temp SET row_security=on
    AS $perception_export$
    DECLARE relations text[]:=ARRAY['perception_private.kinds','perception_private.sources','perception_private.source_refs','perception_private.suppression_refs','public.timeline','perception_private.receipts','public.situation_slots','public.owner_modes','public.perception_conditions','public.perception_suppressions']; n integer;
    BEGIN
        -- Validate the complete fixed catalog even for empty populations.
        PERFORM * FROM perception_backup.export_schema_v1();
        FOR n IN 1..cardinality(relations) LOOP
            RETURN QUERY EXECUTE format('SELECT %s,%L::text,to_jsonb(t) FROM %s t',n,relations[n],relations[n]);
        END LOOP;
    END;
    $perception_export$;

    CREATE OR REPLACE FUNCTION perception_backup.restore_v1(rows jsonb) RETURNS void
    LANGUAGE plpgsql VOLATILE SECURITY DEFINER
    SET search_path=pg_catalog,pg_temp SET row_security=on
    AS $perception_restore$
    DECLARE relations text[]:=ARRAY['perception_private.kinds','perception_private.sources','perception_private.source_refs','perception_private.suppression_refs','public.timeline','perception_private.receipts','public.situation_slots','public.owner_modes','public.perception_conditions','public.perception_suppressions']; relation_name text; n integer; item jsonb;
        row_data jsonb; columns_expected text[]; count_existing bigint;
    BEGIN
        PERFORM * FROM perception_backup.export_schema_v1();
        IF rows IS NULL OR jsonb_typeof(rows)<>'array' THEN
            RAISE EXCEPTION 'perception restore requires a closed staged array'; END IF;
        -- Validate every envelope and exact column set before touching any row.
        FOR item IN SELECT value FROM jsonb_array_elements(rows) LOOP
            IF jsonb_typeof(item)<>'object' OR item-ARRAY['ordinal','relation','row']<>'{}'::jsonb
                OR NOT item ?& ARRAY['ordinal','relation','row']
                OR jsonb_typeof(item->'ordinal')<>'number' OR jsonb_typeof(item->'relation')<>'string'
                OR jsonb_typeof(item->'row')<>'object' THEN
                RAISE EXCEPTION 'perception restore malformed envelope'; END IF;
            n:=array_position(relations,item->>'relation');
            IF n IS NULL OR item->>'ordinal' IS DISTINCT FROM n::text THEN
                RAISE EXCEPTION 'perception restore foreign relation or ordinal'; END IF;
            SELECT array_agg(attname::text ORDER BY attnum) INTO columns_expected FROM pg_attribute
                WHERE attrelid=relations[n]::regclass AND attnum>0 AND NOT attisdropped;
            row_data:=item->'row';
            IF NOT row_data ?& columns_expected OR row_data-columns_expected<>'{}'::jsonb THEN
                RAISE EXCEPTION 'perception restore exact columns required'; END IF;
        END LOOP;
        -- Never merge/reseed configured source state or durable history.
        FOREACH relation_name IN ARRAY relations LOOP
            EXECUTE format('SELECT count(*) FROM %s',relation_name) INTO count_existing;
            IF count_existing<>0 THEN RAISE EXCEPTION 'perception restore target is not empty'; END IF;
        END LOOP;
        FOR n IN 1..cardinality(relations) LOOP
            -- Assertions precede self-referencing retractions, independent of UUID order.
            FOR item IN SELECT value FROM jsonb_array_elements(rows)
                WHERE value->>'relation'=relations[n]
                ORDER BY CASE WHEN value->'row'->>'operation'='retract' THEN 1 ELSE 0 END,value->'row'->>'created_at',value->'row'->>'id' LOOP
                EXECUTE format('INSERT INTO %s SELECT (jsonb_populate_record(NULL::%s,$1)).*',relations[n],relations[n]) USING item->'row';
            END LOOP;
        END LOOP;
    END;
    $perception_restore$;
    FOREACH f IN ARRAY ARRAY['perception_backup.export_v1()'::regprocedure,
        'perception_backup.export_schema_v1()'::regprocedure,'perception_backup.restore_v1(jsonb)'::regprocedure] LOOP
        EXECUTE format('ALTER FUNCTION %s OWNER TO perception_owner',f);
        EXECUTE format('REVOKE ALL ON FUNCTION %s FROM PUBLIC',f);
        EXECUTE format('GRANT EXECUTE ON FUNCTION %s TO %I',f,
            CASE WHEN f='perception_backup.restore_v1(jsonb)'::regprocedure THEN 'butlers_backup_restore' ELSE 'butlers_backup_export' END);
    END LOOP;
    REVOKE ALL ON SCHEMA perception_backup FROM PUBLIC;
    GRANT USAGE ON SCHEMA perception_backup TO butlers_backup_export,butlers_backup_restore;
    -- PERCEPTION_BACKUP_END

    IF to_regclass('public.entities') IS NOT NULL THEN
        GRANT SELECT ON public.entities TO perception_owner;
    END IF;
END $perception_install$;
REVOKE ALL ON FUNCTION perception_admin.install_interface() FROM PUBLIC;

CREATE OR REPLACE FUNCTION perception_admin.finalize_interface() RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $perception_finalize$
DECLARE t text; r record;
BEGIN
    -- Re-run the fixed definitions and post-baseline revocations, never re-grant
    -- a table directly to a service or ordinary migration/domain identity.
    PERFORM perception_admin.install_interface();
    FOREACH t IN ARRAY ARRAY['public.situation_slots','public.owner_modes','public.timeline',
        'public.perception_conditions','public.perception_suppressions',
        'perception_private.kinds','perception_private.sources','perception_private.source_refs','perception_private.suppression_refs','perception_private.receipts'] LOOP
        IF NOT EXISTS (SELECT 1 FROM pg_class WHERE oid=t::regclass
            AND relowner='perception_owner'::regrole AND relrowsecurity AND relforcerowsecurity) THEN
            RAISE EXCEPTION 'perception finalization refused';
        END IF;
    END LOOP;
    IF to_regclass('public.entities') IS NOT NULL THEN
        GRANT SELECT ON public.entities TO perception_owner;
    END IF;
    FOR r IN SELECT rolname FROM pg_roles WHERE rolname LIKE 'perception_%' LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname=r.rolname AND
            (rolsuper OR rolbypassrls OR (r.rolname='perception_owner' AND rolcanlogin)
             OR rolinherit OR rolcreatedb OR rolcreaterole OR rolreplication))
            OR EXISTS (SELECT 1 FROM pg_auth_members WHERE roleid=r.rolname::regrole OR member=r.rolname::regrole) THEN
            RAISE EXCEPTION 'perception role isolation refused';
        END IF;
    END LOOP;
END $perception_finalize$;
REVOKE ALL ON FUNCTION perception_admin.finalize_interface() FROM PUBLIC;
CREATE OR REPLACE FUNCTION perception_admin.rollback_interface() RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $perception_rollback$
BEGIN
    LOCK TABLE public.timeline,public.situation_slots,public.owner_modes,
        public.perception_conditions,public.perception_suppressions IN ACCESS EXCLUSIVE MODE;
    IF EXISTS(SELECT 1 FROM public.timeline) OR EXISTS(SELECT 1 FROM public.situation_slots)
        OR EXISTS(SELECT 1 FROM public.owner_modes) OR EXISTS(SELECT 1 FROM public.perception_conditions)
        OR EXISTS(SELECT 1 FROM public.perception_suppressions) THEN
        RAISE EXCEPTION 'perception downgrade retains durable history; forward remediation required';
    END IF;
    -- Empty additive shared objects intentionally remain for another core schema.
    -- This retires no producer, reader, role or authority and deletes no history.
END $perception_rollback$;
REVOKE ALL ON FUNCTION perception_admin.rollback_interface() FROM PUBLIC;
DO $perception_grant_installer$
DECLARE migration name;
BEGIN
    SELECT migration_role INTO migration FROM perception_admin.bootstrap_configuration WHERE singleton;
    EXECUTE format('GRANT USAGE ON SCHEMA perception_admin TO %I',migration);
    EXECUTE format('GRANT EXECUTE ON FUNCTION perception_admin.install_interface() TO %I',migration);
    EXECUTE format('GRANT EXECUTE ON FUNCTION perception_admin.rollback_interface() TO %I',migration);
    -- finalize is NOT a migration API. Only the fixed bootstrap owner may call.
    EXECUTE format('REVOKE ALL ON FUNCTION perception_admin.finalize_interface() FROM %I',migration);
    IF to_regclass('public.situation_slots') IS NOT NULL THEN
        PERFORM perception_admin.finalize_interface();
    END IF;
END $perception_grant_installer$;

-- ── Switchboard goal-ledger grants (sw_091, bu-m1u7zy.21) ──────────────────────
-- The own-schema grant above hands butler_switchboard_rw TRIGGER and full DML on every
-- switchboard table, the goal ledger included. Put each ledger table back on its explicit
-- grants (never TRIGGER, REFERENCES or TRUNCATE). A no-op until sw_091 has run.
DO $ledger_grants$
BEGIN
    IF to_regprocedure('switchboard.apply_ledger_grants()') IS NOT NULL THEN
        PERFORM switchboard.apply_ledger_grants();
    END IF;
END
$ledger_grants$;

-- ── Retire the old shared login's install/teardown EXECUTE (bu-dss7he.25) ─────
-- Opt-in with the migration-role rotation: PGOPTIONS="-c butlers.rotate_migration_role_from=<old
-- shared login>". Unset, this block does nothing, so the shared-login-as-migrator setup
-- keeps working. These SECURITY DEFINER functions have no caller check, and
-- deactivate_interface revokes every claim and binding, so after the rotation only the
-- new migration role may hold EXECUTE. Runs last, after every section has granted to the
-- rotated pin, and runs as the superuser, so it can revoke grants whatever their grantor.
DO $rotation_revoke_install$
DECLARE
    _old NAME := NULLIF(current_setting('butlers.rotate_migration_role_from', true), '')::name;
    _fn TEXT;
BEGIN
    IF _old IS NULL THEN
        RETURN;
    END IF;
    FOREACH _fn IN ARRAY ARRAY[
        'dashboard_attention.install_interface()',
        'dashboard_attention.finalize_interface()',
        'dashboard_attention.deactivate_interface()',
        'dashboard_stepup.install_interface()',
        'dashboard_stepup.finalize_interface()',
        'dashboard_stepup.deactivate_interface()',
        'perception_admin.install_interface()',
        'perception_admin.rollback_interface()'
    ] LOOP
        IF to_regprocedure(_fn) IS NOT NULL THEN
            EXECUTE format('REVOKE ALL ON FUNCTION %s FROM %I', _fn, _old);
        END IF;
    END LOOP;
END
$rotation_revoke_install$;
