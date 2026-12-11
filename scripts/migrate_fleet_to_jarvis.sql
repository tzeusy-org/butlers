-- =============================================================================
-- Data-preserving fleet consolidation into the unified Jarvis Super-Butler schema
-- =============================================================================
--
-- Consolidates operational, memory, approvals, and calendar tables from the 12
-- legacy per-butler schemas (+ chronicler_mem) into a single target schema
-- (default: 'public', configurable via `SET butlers.target_schema = '...'`).
--
-- Safety guarantees:
--   1. Transaction-safe: wrapped in BEGIN / COMMIT (atomic all-or-nothing).
--   2. Strictly non-destructive: NEVER drops, truncates, or mutates any source
--      schema or raw personal domain table (finance.*, health.*, travel.*,
--      relationship.*, chronicler.episodes, home.*, education.*, lifestyle.*,
--      connectors.*, public.entities, public.contacts, etc.).
--   3. Chronicler episodes guard: NEVER reads chronicler.episodes (Chronicler's
--      lived-time domain table). Memory episodes for Chronicler are migrated
--      exclusively from chronicler_mem.episodes with source_domain = 'chronicler'.
--   4. 100% idempotent: safe to run repeatedly (ON CONFLICT DO NOTHING plus
--      deterministic collision-safe key namespacing for `state`).
--   5. Dynamic column intersection: excludes generated columns (`attgenerated <> ''`)
--      and dropped columns so slight schema drift never aborts consolidation.
--   6. Preserves circular/self/cross-table FKs:
--      - facts.supersedes_id (two-pass insert + self-FK backfill)
--      - approval_rules.created_from <-> pending_actions.approval_rule_id
--        (deferred constraints)
--      - approval_events append-only immutability trigger (INSERT-only, never UPDATE)
--        and retention-aware historical provenance (temporarily disables the live-insert
--        action/rule reference guards during consolidation, then re-enables them before
--        COMMIT so retained events whose action/rule rows were pruned migrate losslessly)
--      - calendar_sources / calendar_events / calendar_event_instances ID remapping
--        when multiple legacy schemas synced the same external source_key.
--
-- Usage:
--   # Default target schema ('public'):
--   psql -v ON_ERROR_STOP=1 -f scripts/migrate_fleet_to_jarvis.sql
--
--   # Custom target schema (e.g. 'switchboard' during staging):
--   PGOPTIONS='-c butlers.target_schema=switchboard' \
--     psql -v ON_ERROR_STOP=1 -f scripts/migrate_fleet_to_jarvis.sql
-- =============================================================================

BEGIN;

CREATE OR REPLACE FUNCTION pg_temp._jarvis_common_cols(
    p_target TEXT,
    p_src TEXT,
    p_table TEXT,
    p_exclude TEXT[] DEFAULT ARRAY['source_domain']
) RETURNS TEXT[]
LANGUAGE sql
AS $$
    SELECT array_agg(a_t.attname ORDER BY a_t.attnum)
    FROM pg_attribute a_t
    JOIN pg_class c_t ON c_t.oid = a_t.attrelid
    JOIN pg_namespace n_t ON n_t.oid = c_t.relnamespace
    JOIN pg_attribute a_s ON a_s.attname = a_t.attname
    JOIN pg_class c_s ON c_s.oid = a_s.attrelid
    JOIN pg_namespace n_s ON n_s.oid = c_s.relnamespace
    WHERE n_t.nspname = p_target AND c_t.relname = p_table AND c_t.relkind IN ('r', 'p')
      AND n_s.nspname = p_src    AND c_s.relname = p_table AND c_s.relkind IN ('r', 'p')
      AND a_t.attnum > 0 AND NOT a_t.attisdropped AND a_t.attgenerated = ''
      AND a_s.attnum > 0 AND NOT a_s.attisdropped AND a_s.attgenerated = ''
      AND NOT (a_t.attname = ANY(p_exclude));
$$;

CREATE OR REPLACE FUNCTION pg_temp._jarvis_has_col(
    p_schema TEXT,
    p_table TEXT,
    p_col TEXT
) RETURNS BOOLEAN
LANGUAGE sql
AS $$
    SELECT EXISTS (
        SELECT 1
        FROM pg_attribute a
        JOIN pg_class c ON c.oid = a.attrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = p_schema AND c.relname = p_table
          AND a.attname = p_col AND NOT a.attisdropped
    );
$$;

CREATE OR REPLACE FUNCTION pg_temp._jarvis_copy_table(
    p_target TEXT,
    p_src TEXT,
    p_table TEXT,
    p_domain TEXT,
    p_overrides JSONB DEFAULT '{}'::jsonb,
    p_from_extra TEXT DEFAULT ''
) RETURNS VOID
LANGUAGE plpgsql
AS $$
DECLARE
    v_cols TEXT[];
    v_target_cols TEXT[];
    v_select_exprs TEXT[];
    v_src_count BIGINT;
    v_inserted BIGINT;
BEGIN
    IF to_regclass(format('%I.%I', p_target, p_table)) IS NULL
       OR to_regclass(format('%I.%I', p_src, p_table)) IS NULL THEN
        RETURN;
    END IF;

    v_cols := pg_temp._jarvis_common_cols(p_target, p_src, p_table);
    IF v_cols IS NULL OR array_length(v_cols, 1) IS NULL THEN
        RETURN;
    END IF;

    EXECUTE format('SELECT count(*) FROM %I.%I', p_src, p_table) INTO v_src_count;
    IF v_src_count = 0 THEN
        RETURN;
    END IF;

    v_target_cols := ARRAY(SELECT quote_ident(c) FROM unnest(v_cols) AS c);
    v_select_exprs := ARRAY(
        SELECT COALESCE(p_overrides ->> c, format('s.%I', c))
        FROM unnest(v_cols) AS c
    );

    IF pg_temp._jarvis_has_col(p_target, p_table, 'source_domain') THEN
        v_target_cols := array_append(v_target_cols, 'source_domain');
        IF pg_temp._jarvis_has_col(p_src, p_table, 'source_domain') THEN
            v_select_exprs := array_append(
                v_select_exprs,
                format('COALESCE(s.source_domain, %L)', p_domain)
            );
        ELSE
            v_select_exprs := array_append(v_select_exprs, format('%L', p_domain));
        END IF;
    END IF;

    EXECUTE format(
        'INSERT INTO %I.%I (%s) SELECT %s FROM %I.%I s %s ON CONFLICT DO NOTHING',
        p_target, p_table,
        array_to_string(v_target_cols, ', '),
        array_to_string(v_select_exprs, ', '),
        p_src, p_table,
        p_from_extra
    );
    GET DIAGNOSTICS v_inserted = ROW_COUNT;

    RAISE NOTICE 'migrated %.% -> %.% (source_domain=%): source_rows=%, inserted=%, skipped=%',
        p_src, p_table, p_target, p_table, p_domain,
        v_src_count, v_inserted, v_src_count - v_inserted;
END;
$$;

DO $migrate$
DECLARE
    v_target TEXT := COALESCE(
        NULLIF(btrim(current_setting('butlers.target_schema', true)), ''),
        'public'
    );

    -- Legacy schemas scanned in deterministic order.
    -- `chronicler_mem` maps to source_domain = 'chronicler'.
    v_source_schemas TEXT[] := ARRAY[
        'switchboard',
        'general',
        'health',
        'finance',
        'relationship',
        'travel',
        'lifestyle',
        'home',
        'education',
        'chronicler',
        'messenger',
        'concierge',
        'chronicler_mem'
    ];

    v_domain_tagged_tables TEXT[] := ARRAY[
        'sessions',
        'scheduled_tasks',
        'state',
        'facts',
        'episodes',
        'rules',
        'memory_links',
        'memory_events',
        'pending_actions',
        'approval_rules',
        'approval_events',
        'calendar_sources',
        'calendar_events',
        'calendar_event_instances',
        'calendar_event_entities',
        'calendar_event_participants'
    ];

    v_core_tables TEXT[] := ARRAY[
        'sessions',
        'session_process_logs',
        'corrections',
        'route_inbox',
        'scheduled_tasks',
        'butler_secrets',
        'seasonal_periods',
        'delivery_preferences',
        'deferred_notifications',
        'sessions_friction'
    ];

    v_memory_pre_tables TEXT[] := ARRAY['predicate_registry', 'memory_policies'];
    v_memory_post_tables TEXT[] := ARRAY[
        'episode_tombstones',
        'rules',
        'memory_links',
        'memory_events',
        'knowledge_gaps',
        'knowledge_gap_origins'
    ];
    v_approval_tables TEXT[] := ARRAY[
        'approval_rules',
        'pending_actions',
        'approval_events',
        'autonomy_approval_history',
        'autonomy_suggestions'
    ];

    v_src TEXT;
    v_domain TEXT;
    v_table TEXT;
    v_cols TEXT[];
    v_overrides JSONB;
    v_joins TEXT;
    v_updated BIGINT;
    v_target_count BIGINT;
    v_has_rule_creator_trig BOOLEAN := FALSE;
    v_has_action_ref_trig BOOLEAN := FALSE;
    v_has_rule_ref_trig BOOLEAN := FALSE;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = v_target) THEN
        RAISE EXCEPTION 'Target schema % does not exist', v_target;
    END IF;

    -- Ensure unqualified trigger table lookups resolve against v_target first
    -- while keeping extensions installed in public visible.
    IF v_target = 'public' THEN
        EXECUTE 'SET LOCAL search_path TO pg_temp, public, pg_catalog';
    ELSE
        EXECUTE format('SET LOCAL search_path TO pg_temp, %I, public, pg_catalog', v_target);
    END IF;

    -- Defer circular FKs (approval_rules.created_from -> pending_actions.id).
    SET CONSTRAINTS ALL DEFERRED;

    RAISE NOTICE '=== Jarvis fleet consolidation starting (target_schema=%) ===', v_target;

    -- -------------------------------------------------------------------------
    -- 1. Ensure `source_domain TEXT` exists on consolidated tables in v_target
    -- -------------------------------------------------------------------------
    FOREACH v_table IN ARRAY v_domain_tagged_tables LOOP
        IF to_regclass(format('%I.%I', v_target, v_table)) IS NOT NULL THEN
            EXECUTE format(
                'ALTER TABLE %I.%I ADD COLUMN IF NOT EXISTS source_domain TEXT',
                v_target, v_table
            );
            -- Backfill rows already residing in v_target, EXCEPT approval_events
            -- which enforces an append-only BEFORE UPDATE trigger.
            IF v_table <> 'approval_events' THEN
                EXECUTE format(
                    'UPDATE %I.%I SET source_domain = %L WHERE source_domain IS NULL',
                    v_target, v_table, v_target
                );
            END IF;
        END IF;
    END LOOP;

    -- Temp ID maps for cross-schema calendar deduplication.
    CREATE TEMP TABLE _jarvis_cal_source_map (
        src_schema TEXT NOT NULL,
        old_id UUID NOT NULL,
        new_id UUID NOT NULL,
        PRIMARY KEY (src_schema, old_id)
    ) ON COMMIT DROP;

    CREATE TEMP TABLE _jarvis_cal_event_map (
        src_schema TEXT NOT NULL,
        old_id UUID NOT NULL,
        new_id UUID NOT NULL,
        PRIMARY KEY (src_schema, old_id)
    ) ON COMMIT DROP;

    CREATE TEMP TABLE _jarvis_cal_instance_map (
        src_schema TEXT NOT NULL,
        old_id UUID NOT NULL,
        new_id UUID NOT NULL,
        PRIMARY KEY (src_schema, old_id)
    ) ON COMMIT DROP;

    -- -------------------------------------------------------------------------
    -- 2. Core operational tables
    -- -------------------------------------------------------------------------
    FOREACH v_table IN ARRAY v_core_tables LOOP
        FOREACH v_src IN ARRAY v_source_schemas LOOP
            IF v_src = v_target OR v_src = 'chronicler_mem' THEN
                CONTINUE;
            END IF;
            PERFORM pg_temp._jarvis_copy_table(v_target, v_src, v_table, v_src);
        END LOOP;
    END LOOP;

    -- -------------------------------------------------------------------------
    -- 3. `state` table (collision-safe, idempotent key preservation)
    -- -------------------------------------------------------------------------
    FOREACH v_src IN ARRAY v_source_schemas LOOP
        IF v_src = v_target OR v_src = 'chronicler_mem' THEN
            CONTINUE;
        END IF;
        v_overrides := jsonb_build_object(
            'key',
            format(
                'CASE WHEN EXISTS ('
                'SELECT 1 FROM %I.state existing '
                'WHERE existing.key = s.key '
                '  AND COALESCE(existing.source_domain, %L) <> %L'
                ') THEN %L || '':'' || s.key ELSE s.key END',
                v_target, v_target, v_src, v_src
            )
        );
        PERFORM pg_temp._jarvis_copy_table(v_target, v_src, 'state', v_src, v_overrides);
    END LOOP;

    -- -------------------------------------------------------------------------
    -- 4. Memory module tables
    -- -------------------------------------------------------------------------
    FOREACH v_table IN ARRAY v_memory_pre_tables LOOP
        FOREACH v_src IN ARRAY v_source_schemas LOOP
            IF v_src = v_target THEN
                CONTINUE;
            END IF;
            v_domain := CASE WHEN v_src = 'chronicler_mem' THEN 'chronicler' ELSE v_src END;
            PERFORM pg_temp._jarvis_copy_table(v_target, v_src, v_table, v_domain);
        END LOOP;
    END LOOP;

    -- 4a. Memory `episodes` — DOUBLE-GUARDED to NEVER read chronicler.episodes!
    FOREACH v_src IN ARRAY v_source_schemas LOOP
        IF v_src = v_target OR v_src = 'chronicler' THEN
            CONTINUE;
        END IF;
        IF to_regclass(format('%I.episodes', v_src)) IS NULL THEN
            CONTINUE;
        END IF;
        IF NOT pg_temp._jarvis_has_col(v_src, 'episodes', 'consolidation_status') THEN
            RAISE NOTICE 'skipping non-memory table %.episodes', v_src;
            CONTINUE;
        END IF;
        v_domain := CASE WHEN v_src = 'chronicler_mem' THEN 'chronicler' ELSE v_src END;
        PERFORM pg_temp._jarvis_copy_table(v_target, v_src, 'episodes', v_domain);
    END LOOP;

    -- 4b. Memory `facts` — Pass 1 (supersedes_id = NULL) + Pass 2 (restore self-FK)
    FOREACH v_src IN ARRAY v_source_schemas LOOP
        IF v_src = v_target THEN
            CONTINUE;
        END IF;
        v_domain := CASE WHEN v_src = 'chronicler_mem' THEN 'chronicler' ELSE v_src END;
        PERFORM pg_temp._jarvis_copy_table(
            v_target, v_src, 'facts', v_domain,
            '{"supersedes_id": "NULL::uuid"}'::jsonb
        );
    END LOOP;

    IF to_regclass(format('%I.facts', v_target)) IS NOT NULL THEN
        FOREACH v_src IN ARRAY v_source_schemas LOOP
            IF v_src = v_target OR to_regclass(format('%I.facts', v_src)) IS NULL THEN
                CONTINUE;
            END IF;
            EXECUTE format(
                'UPDATE %I.facts t '
                'SET supersedes_id = s.supersedes_id '
                'FROM %I.facts s '
                'WHERE t.id = s.id '
                '  AND s.supersedes_id IS NOT NULL '
                '  AND t.supersedes_id IS NULL '
                '  AND EXISTS (SELECT 1 FROM %I.facts parent WHERE parent.id = s.supersedes_id)',
                v_target, v_src, v_target
            );
            GET DIAGNOSTICS v_updated = ROW_COUNT;
            IF v_updated > 0 THEN
                RAISE NOTICE 'restored %.facts.supersedes_id from %.facts: updated=%',
                    v_target, v_src, v_updated;
            END IF;
        END LOOP;
    END IF;

    -- 4c. Remaining memory tables
    FOREACH v_table IN ARRAY v_memory_post_tables LOOP
        FOREACH v_src IN ARRAY v_source_schemas LOOP
            IF v_src = v_target THEN
                CONTINUE;
            END IF;
            v_domain := CASE WHEN v_src = 'chronicler_mem' THEN 'chronicler' ELSE v_src END;
            PERFORM pg_temp._jarvis_copy_table(v_target, v_src, v_table, v_domain);
        END LOOP;
    END LOOP;

    -- -------------------------------------------------------------------------
    -- 5. Approvals module tables (circular FK deferred until COMMIT)
    -- -------------------------------------------------------------------------
    -- Historical approval_rules / approval_events rows in legacy schemas may
    -- legitimately reference pending_actions or approval_rules rows pruned by
    -- retention (approvals_008 / approvals_009 / approvals_011). Temporarily
    -- disable the three live-insert reference guards on v_target during
    -- consolidation and re-enable them unconditionally before COMMIT (rolled
    -- back automatically on error).
    IF to_regclass(format('%I.approval_rules', v_target)) IS NOT NULL THEN
        SELECT EXISTS (
            SELECT 1 FROM pg_trigger t
            WHERE t.tgrelid = to_regclass(format('%I.approval_rules', v_target))
              AND t.tgname = 'trg_approval_rules_created_from_reference'
              AND NOT t.tgisinternal
              AND t.tgenabled <> 'D'
        ) INTO v_has_rule_creator_trig;

        IF v_has_rule_creator_trig THEN
            EXECUTE format(
                'ALTER TABLE %I.approval_rules DISABLE TRIGGER trg_approval_rules_created_from_reference',
                v_target
            );
        END IF;
    END IF;

    IF to_regclass(format('%I.approval_events', v_target)) IS NOT NULL THEN
        SELECT EXISTS (
            SELECT 1 FROM pg_trigger t
            WHERE t.tgrelid = to_regclass(format('%I.approval_events', v_target))
              AND t.tgname = 'trg_approval_events_action_reference'
              AND NOT t.tgisinternal
              AND t.tgenabled <> 'D'
        ) INTO v_has_action_ref_trig;

        SELECT EXISTS (
            SELECT 1 FROM pg_trigger t
            WHERE t.tgrelid = to_regclass(format('%I.approval_events', v_target))
              AND t.tgname = 'trg_approval_events_rule_reference'
              AND NOT t.tgisinternal
              AND t.tgenabled <> 'D'
        ) INTO v_has_rule_ref_trig;

        IF v_has_action_ref_trig THEN
            EXECUTE format(
                'ALTER TABLE %I.approval_events DISABLE TRIGGER trg_approval_events_action_reference',
                v_target
            );
        END IF;
        IF v_has_rule_ref_trig THEN
            EXECUTE format(
                'ALTER TABLE %I.approval_events DISABLE TRIGGER trg_approval_events_rule_reference',
                v_target
            );
        END IF;
    END IF;

    FOREACH v_table IN ARRAY v_approval_tables LOOP
        FOREACH v_src IN ARRAY v_source_schemas LOOP
            IF v_src = v_target OR v_src = 'chronicler_mem' THEN
                CONTINUE;
            END IF;
            PERFORM pg_temp._jarvis_copy_table(v_target, v_src, v_table, v_src);
        END LOOP;
    END LOOP;

    IF v_has_rule_creator_trig THEN
        EXECUTE format(
            'ALTER TABLE %I.approval_rules ENABLE TRIGGER trg_approval_rules_created_from_reference',
            v_target
        );
    END IF;
    IF v_has_action_ref_trig THEN
        EXECUTE format(
            'ALTER TABLE %I.approval_events ENABLE TRIGGER trg_approval_events_action_reference',
            v_target
        );
    END IF;
    IF v_has_rule_ref_trig THEN
        EXECUTE format(
            'ALTER TABLE %I.approval_events ENABLE TRIGGER trg_approval_events_rule_reference',
            v_target
        );
    END IF;

    -- -------------------------------------------------------------------------
    -- 6. Calendar tables with FK ID remapping across schemas
    -- -------------------------------------------------------------------------
    IF to_regclass(format('%I.calendar_sources', v_target)) IS NOT NULL THEN
        -- 6a. calendar_sources + source_id map
        FOREACH v_src IN ARRAY v_source_schemas LOOP
            IF v_src = v_target OR v_src = 'chronicler_mem'
               OR to_regclass(format('%I.calendar_sources', v_src)) IS NULL THEN
                CONTINUE;
            END IF;
            PERFORM pg_temp._jarvis_copy_table(v_target, v_src, 'calendar_sources', v_src);
            EXECUTE format(
                'INSERT INTO _jarvis_cal_source_map (src_schema, old_id, new_id) '
                'SELECT %L, s.id, t.id '
                'FROM %I.calendar_sources s '
                'JOIN %I.calendar_sources t ON t.source_key = s.source_key '
                'ON CONFLICT DO NOTHING',
                v_src, v_src, v_target
            );
        END LOOP;

        -- 6b. calendar_sync_cursors
        FOREACH v_src IN ARRAY v_source_schemas LOOP
            IF v_src = v_target OR v_src = 'chronicler_mem' THEN
                CONTINUE;
            END IF;
            PERFORM pg_temp._jarvis_copy_table(
                v_target, v_src, 'calendar_sync_cursors', v_src,
                '{"source_id": "COALESCE(sm.new_id, s.source_id)"}'::jsonb,
                format('LEFT JOIN _jarvis_cal_source_map sm ON sm.src_schema = %L AND sm.old_id = s.source_id', v_src)
            );
        END LOOP;

        -- 6c. calendar_events + event_id map
        FOREACH v_src IN ARRAY v_source_schemas LOOP
            IF v_src = v_target OR v_src = 'chronicler_mem'
               OR to_regclass(format('%I.calendar_events', v_src)) IS NULL THEN
                CONTINUE;
            END IF;
            PERFORM pg_temp._jarvis_copy_table(
                v_target, v_src, 'calendar_events', v_src,
                '{"source_id": "COALESCE(sm.new_id, s.source_id)"}'::jsonb,
                format('LEFT JOIN _jarvis_cal_source_map sm ON sm.src_schema = %L AND sm.old_id = s.source_id', v_src)
            );
            EXECUTE format(
                'INSERT INTO _jarvis_cal_event_map (src_schema, old_id, new_id) '
                'SELECT %L, s.id, t.id '
                'FROM %I.calendar_events s '
                'LEFT JOIN _jarvis_cal_source_map sm '
                '  ON sm.src_schema = %L AND sm.old_id = s.source_id '
                'JOIN %I.calendar_events t '
                '  ON t.source_id = COALESCE(sm.new_id, s.source_id) '
                ' AND t.origin_ref = s.origin_ref '
                'ON CONFLICT DO NOTHING',
                v_src, v_src, v_src, v_target
            );
        END LOOP;

        -- 6d. calendar_event_instances + instance_id map
        FOREACH v_src IN ARRAY v_source_schemas LOOP
            IF v_src = v_target OR v_src = 'chronicler_mem'
               OR to_regclass(format('%I.calendar_event_instances', v_src)) IS NULL THEN
                CONTINUE;
            END IF;
            PERFORM pg_temp._jarvis_copy_table(
                v_target, v_src, 'calendar_event_instances', v_src,
                '{"source_id": "COALESCE(sm.new_id, s.source_id)", "event_id": "COALESCE(em.new_id, s.event_id)"}'::jsonb,
                format(
                    'LEFT JOIN _jarvis_cal_source_map sm ON sm.src_schema = %L AND sm.old_id = s.source_id '
                    'LEFT JOIN _jarvis_cal_event_map em ON em.src_schema = %L AND em.old_id = s.event_id',
                    v_src, v_src
                )
            );
            EXECUTE format(
                'INSERT INTO _jarvis_cal_instance_map (src_schema, old_id, new_id) '
                'SELECT %L, s.id, t.id '
                'FROM %I.calendar_event_instances s '
                'LEFT JOIN _jarvis_cal_event_map em '
                '  ON em.src_schema = %L AND em.old_id = s.event_id '
                'JOIN %I.calendar_event_instances t '
                '  ON t.event_id = COALESCE(em.new_id, s.event_id) '
                ' AND t.origin_instance_ref = s.origin_instance_ref '
                'ON CONFLICT DO NOTHING',
                v_src, v_src, v_src, v_target
            );
        END LOOP;

        -- 6e. Event-child calendar tables
        FOREACH v_table IN ARRAY ARRAY[
            'calendar_event_entities',
            'calendar_event_participants',
            'calendar_owner_agreements',
            'reminder_receipts',
            'calendar_action_log'
        ] LOOP
            FOREACH v_src IN ARRAY v_source_schemas LOOP
                IF v_src = v_target OR v_src = 'chronicler_mem'
                   OR to_regclass(format('%I.%I', v_src, v_table)) IS NULL THEN
                    CONTINUE;
                END IF;
                v_cols := pg_temp._jarvis_common_cols(v_target, v_src, v_table);
                IF v_cols IS NULL THEN
                    CONTINUE;
                END IF;
                v_overrides := '{}'::jsonb;
                v_joins := '';
                IF 'source_id' = ANY(v_cols) THEN
                    v_overrides := v_overrides || '{"source_id": "COALESCE(sm.new_id, s.source_id)"}'::jsonb;
                    v_joins := v_joins || format(
                        ' LEFT JOIN _jarvis_cal_source_map sm ON sm.src_schema = %L AND sm.old_id = s.source_id',
                        v_src
                    );
                END IF;
                IF 'event_id' = ANY(v_cols) THEN
                    v_overrides := v_overrides || '{"event_id": "COALESCE(em.new_id, s.event_id)"}'::jsonb;
                    v_joins := v_joins || format(
                        ' LEFT JOIN _jarvis_cal_event_map em ON em.src_schema = %L AND em.old_id = s.event_id',
                        v_src
                    );
                END IF;
                IF 'reminder_event_id' = ANY(v_cols) THEN
                    v_overrides := v_overrides || '{"reminder_event_id": "COALESCE(rem.new_id, s.reminder_event_id)"}'::jsonb;
                    v_joins := v_joins || format(
                        ' LEFT JOIN _jarvis_cal_event_map rem ON rem.src_schema = %L AND rem.old_id = s.reminder_event_id',
                        v_src
                    );
                END IF;
                IF 'instance_id' = ANY(v_cols) THEN
                    v_overrides := v_overrides || '{"instance_id": "COALESCE(im.new_id, s.instance_id)"}'::jsonb;
                    v_joins := v_joins || format(
                        ' LEFT JOIN _jarvis_cal_instance_map im ON im.src_schema = %L AND im.old_id = s.instance_id',
                        v_src
                    );
                END IF;
                PERFORM pg_temp._jarvis_copy_table(v_target, v_src, v_table, v_src, v_overrides, v_joins);
            END LOOP;
        END LOOP;
    END IF;

    -- -------------------------------------------------------------------------
    -- 7. Final parity summary
    -- -------------------------------------------------------------------------
    RAISE NOTICE '=== Jarvis consolidation target summary (schema=%) ===', v_target;
    FOREACH v_table IN ARRAY v_domain_tagged_tables LOOP
        IF to_regclass(format('%I.%I', v_target, v_table)) IS NOT NULL THEN
            EXECUTE format('SELECT count(*) FROM %I.%I', v_target, v_table) INTO v_target_count;
            RAISE NOTICE '  %.%: total_rows=%', v_target, v_table, v_target_count;
        END IF;
    END LOOP;
END
$migrate$;

COMMIT;
