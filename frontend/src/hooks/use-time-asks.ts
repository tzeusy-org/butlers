/** Queries for the "Asked for your time" strip (bu-5ii4gj.8 S1). */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import {
  getTimeAsks,
  offerTimeAsk,
  openTimeAsk,
  withdrawTimeAsk,
  type TimeAskOpenInput,
} from "@/api/time-asks.ts";
import { POLL_BUS_RECONCILE_MS } from "@/lib/poll-policy.ts";

export const TIME_ASKS_QUERY_KEY = ["calendar-time-asks"] as const;

/** Always read: the strip names what is held, and the grid draws the held slots. */
export function useTimeAsks() {
  return useQuery({
    queryKey: TIME_ASKS_QUERY_KEY,
    queryFn: getTimeAsks,
    staleTime: 30_000,
    refetchInterval: POLL_BUS_RECONCILE_MS,
  });
}

function useRefreshing<TArgs, TResult>(fn: (args: TArgs) => Promise<TResult>) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: fn,
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: TIME_ASKS_QUERY_KEY });
      void queryClient.invalidateQueries({ queryKey: ["calendar-workspace"] });
    },
  });
}

export const useOpenTimeAsk = () => useRefreshing((input: TimeAskOpenInput) => openTimeAsk(input));

export const useOfferTimeAsk = () =>
  useRefreshing((a: { askId: string; digest: string; version: number }) =>
    offerTimeAsk(a.askId, a.digest, a.version),
  );

export const useWithdrawTimeAsk = () =>
  useRefreshing((a: { askId: string; version: number }) => withdrawTimeAsk(a.askId, a.version));
