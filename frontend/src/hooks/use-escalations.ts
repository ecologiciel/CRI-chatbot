import {
  useQuery,
  useInfiniteQuery,
  useMutation,
  useQueryClient,
} from "@tanstack/react-query";
import { useEffect, useRef, useState, useCallback } from "react";
import { useApiClient, useAuth } from "@/hooks/use-auth";
import { inTenant } from "../lib/tenant-query";
import type {
  Escalation,
  EscalationStatus,
  EscalationPriority,
  EscalationStatsData,
  EscalationMessage,
  EscalationRespondPayload,
  EscalationResolvePayload,
  EscalationWebSocketEvent,
} from "@/types/escalation";
import type { PaginatedResponse } from "@/types/api";

// ---------------------------------------------------------------------------
// Query params
// ---------------------------------------------------------------------------

interface EscalationsParams {
  page?: number;
  page_size?: number;
  status?: EscalationStatus;
  priority?: EscalationPriority;
}

// ---------------------------------------------------------------------------
// Queries
// ---------------------------------------------------------------------------

export function useEscalations(params?: EscalationsParams) {
  const api = useApiClient();
  const tenant = api.getTenantId();
  return useQuery({
    queryKey: ["escalations", params, tenant] as const,
    queryFn: () =>
      inTenant(api, tenant, () => api.get<PaginatedResponse<Escalation>>("/escalations", {
        page: params?.page,
        page_size: params?.page_size,
        status: params?.status || undefined,
        priority: params?.priority || undefined,
      })),
    enabled: !!tenant,
    // Redis/WebSocket notifications are best-effort; refresh even if one is lost.
    refetchInterval: 30_000,
    refetchOnWindowFocus: "always",
  });
}

export function useEscalation(escalationId: string | null) {
  const api = useApiClient();
  const tenant = api.getTenantId();
  return useQuery({
    queryKey: ["escalations", "detail", escalationId, tenant] as const,
    queryFn: () => inTenant(api, tenant, () => api.get<Escalation>(`/escalations/${escalationId}`)),
    enabled: !!escalationId && !!tenant,
    // Keep the case status current after a missed event.
    refetchInterval: 15_000,
    refetchOnWindowFocus: "always",
  });
}

export function useEscalationStats() {
  const api = useApiClient();
  const tenant = api.getTenantId();
  return useQuery({
    queryKey: ["escalation-stats", tenant] as const,
    queryFn: () => inTenant(api, tenant, () => api.get<EscalationStatsData>("/escalations/stats")),
    enabled: !!tenant,
    refetchInterval: 30_000,
    refetchOnWindowFocus: "always",
  });
}

export function useEscalationConversation(escalationId: string | null) {
  const api = useApiClient();
  const tenant = api.getTenantId();
  return useInfiniteQuery({
    queryKey: ["escalations", escalationId, "conversation", tenant] as const,
    initialPageParam: null as string | null,
    queryFn: ({ pageParam }) =>
      inTenant(api, tenant, () => api.get<EscalationMessage[]>(`/escalations/${escalationId}/conversation`, {
        before_id: pageParam ?? undefined,
      })),
    getNextPageParam: (page) => page.length === 50 ? page[0].id : undefined,
    enabled: !!escalationId && !!tenant,
    // Redis/WebSocket delivery is not durable; poll while the conversation is open.
    refetchInterval: 15_000,
    refetchOnWindowFocus: "always",
  });
}

// ---------------------------------------------------------------------------
// Mutations
// ---------------------------------------------------------------------------

export function useAssignEscalation() {
  const api = useApiClient();
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (id: string) =>
      api.post<Escalation>(`/escalations/${id}/assign`, {}),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["escalations"] });
      queryClient.invalidateQueries({ queryKey: ["escalation-stats"] });
    },
  });
}

export function useRespondEscalation() {
  const api = useApiClient();
  const queryClient = useQueryClient();

  return useMutation({
    retry: 0,
    mutationFn: ({
      id,
      data,
    }: {
      id: string;
      data: EscalationRespondPayload;
    }) => api.post<{ wamid: string }>(`/escalations/${id}/respond`, data),
    onSuccess: (_data, variables) => {
      queryClient.invalidateQueries({
        queryKey: ["escalations", variables.id, "conversation"],
      });
      queryClient.invalidateQueries({ queryKey: ["escalations"] });
    },
  });
}

export function useCloseEscalation() {
  const api = useApiClient();
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({
      id,
      data,
    }: {
      id: string;
      data: EscalationResolvePayload;
    }) => api.post<Escalation>(`/escalations/${id}/close`, data),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["escalations"] });
      queryClient.invalidateQueries({ queryKey: ["escalation-stats"] });
    },
  });
}

// ---------------------------------------------------------------------------
// WebSocket hook
// ---------------------------------------------------------------------------

const MAX_RECONNECT_DELAY = 30_000;
const PING_INTERVAL = 30_000;
function websocketBase(): string {
  const configured = process.env.NEXT_PUBLIC_WS_URL || process.env.NEXT_PUBLIC_API_URL;
  return (configured || window.location.origin).replace(/^http/, "ws").replace(/\/$/, "");
}

export function useEscalationWebSocket() {
  const { admin } = useAuth();
  const api = useApiClient();
  const queryClient = useQueryClient();

  const [isConnected, setIsConnected] = useState(false);
  const [lastEvent, setLastEvent] =
    useState<EscalationWebSocketEvent | null>(null);

  const wsRef = useRef<WebSocket | null>(null);
  const reconnectTimeoutRef = useRef<ReturnType<typeof setTimeout>>(undefined);
  const pingIntervalRef = useRef<ReturnType<typeof setInterval>>(undefined);
  const reconnectAttempts = useRef(0);
  const mountedRef = useRef(true);

  const tenantId = admin ? api.getTenantId() : null;

  const invalidateAll = useCallback(() => {
    queryClient.invalidateQueries({ queryKey: ["escalations"] });
    queryClient.invalidateQueries({ queryKey: ["escalation-stats"] });
  }, [queryClient]);

  const connect = useCallback(() => {
    if (!tenantId || !mountedRef.current) return;

    const wsUrl = `${websocketBase()}/ws/escalations/${encodeURIComponent(tenantId)}`;

    try {
      const ws = new WebSocket(wsUrl);
      wsRef.current = ws;

      ws.onopen = () => {
        if (!mountedRef.current) return;
        const token = api.getAccessToken();
        if (!token) {
          ws.close();
          return;
        }
        ws.send(JSON.stringify({ type: "auth", token }));

        // Start periodic ping
        pingIntervalRef.current = setInterval(() => {
          if (ws.readyState === WebSocket.OPEN) {
            ws.send("ping");
          }
        }, PING_INTERVAL);
      };

      ws.onmessage = (event) => {
        if (!mountedRef.current) return;
        if (event.data === "pong") return;

        try {
          const parsed = JSON.parse(event.data) as { event?: string };
          if (parsed.event === "authenticated") {
            setIsConnected(true);
            reconnectAttempts.current = 0;
            return;
          }
          if (parsed.event === "pong") return;
          setLastEvent(parsed as EscalationWebSocketEvent);
          invalidateAll();
        } catch {
          // Ignore non-JSON messages
        }
      };

      ws.onclose = () => {
        if (!mountedRef.current) return;
        setIsConnected(false);
        clearInterval(pingIntervalRef.current);

        // Reconnect with exponential backoff
        const delay = Math.min(
          1000 * Math.pow(2, reconnectAttempts.current),
          MAX_RECONNECT_DELAY,
        );
        reconnectTimeoutRef.current = setTimeout(() => {
          reconnectAttempts.current++;
          connect();
        }, delay);
      };

      ws.onerror = () => {
        ws.close();
      };
    } catch {
      // WebSocket constructor can throw if URL is invalid
    }
  }, [tenantId, api, invalidateAll]);

  useEffect(() => {
    mountedRef.current = true;
    connect();

    return () => {
      mountedRef.current = false;
      wsRef.current?.close();
      clearTimeout(reconnectTimeoutRef.current);
      clearInterval(pingIntervalRef.current);
    };
  }, [connect]);

  return { isConnected, lastEvent };
}
