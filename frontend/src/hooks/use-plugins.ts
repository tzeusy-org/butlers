import { useQuery } from "@tanstack/react-query";

import { apiFetch } from "@/api/client";
import type { ApiResponse } from "@/api/types";

export interface PluginSummary {
  name: string;
  display_name: string;
  description: string;
  schema_name: string | null;
  enabled: boolean;
  modules: string[];
  schedule_count: number;
  has_api_router: boolean;
  has_migrations: boolean;
  skills: string[];
  keywords: string[];
}

export function getPlugins(): Promise<ApiResponse<PluginSummary[]>> {
  return apiFetch<ApiResponse<PluginSummary[]>>("/plugins");
}

export function usePlugins() {
  return useQuery({
    queryKey: ["plugins"],
    queryFn: getPlugins,
    staleTime: 60_000,
  });
}
