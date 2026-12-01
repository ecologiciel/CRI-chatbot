"use client";

import * as React from "react";
import type { Admin } from "@/types";
import type { LoginCredentials } from "@/types/auth";
import { ApiClient, initApiClient, ApiError, clearSelectedTenant } from "@/lib/api-client";

// ---------------------------------------------------------------------------
// Context types
// ---------------------------------------------------------------------------

interface AuthContextValue {
  admin: Admin | null;
  isAuthenticated: boolean;
  isLoading: boolean;
  apiClient: ApiClient;
  login: (credentials: LoginCredentials) => Promise<Admin>;
  logout: () => Promise<void>;
  endSession: () => void;
}

const AuthContext = React.createContext<AuthContextValue | null>(null);

// ---------------------------------------------------------------------------
// Constants
// ---------------------------------------------------------------------------

const REFRESH_TOKEN_KEY = "cri_refresh_token";
const RESTORE_BLOCKED_KEY = "cri_session_restore_blocked";
const API_BASE_URL =
  process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000";

// ---------------------------------------------------------------------------
// Provider
// ---------------------------------------------------------------------------

export function AuthProvider({ children }: { children: React.ReactNode }) {
  // Access token lives in a ref (memory only — never localStorage)
  const accessTokenRef = React.useRef<string | null>(null);
  const ownedRefreshTokenRef = React.useRef<string | null>(null);

  const [admin, setAdmin] = React.useState<Admin | null>(null);
  const [isLoading, setIsLoading] = React.useState(true);

  // ── Stable callbacks for ApiClient ──────────────────────────────────────

  const getAccessToken = React.useCallback(() => accessTokenRef.current, []);

  const getRefreshToken = React.useCallback(() => {
    if (typeof window === "undefined") return null;
    const owned = ownedRefreshTokenRef.current;
    return owned && localStorage.getItem(REFRESH_TOKEN_KEY) === owned ? owned : null;
  }, []);

  const setTokens = React.useCallback(
    (access: string, refresh: string) => {
      accessTokenRef.current = access;
      ownedRefreshTokenRef.current = refresh;
      if (typeof window !== "undefined") {
        localStorage.setItem(REFRESH_TOKEN_KEY, refresh);
      }
    },
    [],
  );

  const clearTokens = React.useCallback(() => {
    accessTokenRef.current = null;
    if (typeof window !== "undefined") {
      const shared = localStorage.getItem(REFRESH_TOKEN_KEY);
      if (ownedRefreshTokenRef.current && shared && shared !== ownedRefreshTokenRef.current) {
        // A different tab replaced the shared session. Do not silently adopt
        // that account after this tab reloads to the login screen.
        sessionStorage.setItem(RESTORE_BLOCKED_KEY, "1");
      }
      if (ownedRefreshTokenRef.current && shared === ownedRefreshTokenRef.current) {
        localStorage.removeItem(REFRESH_TOKEN_KEY);
      }
    }
    ownedRefreshTokenRef.current = null;
    clearSelectedTenant();
    setAdmin(null);
  }, []);

  const onAuthFailure = React.useCallback(() => {
    clearTokens();
    // Clear in-memory query data before another account signs in.
    // eslint-disable-next-line @next/next/no-location-assign-relative-destination
    window.location.assign(`${process.env.NEXT_PUBLIC_BASE_PATH || ""}/login`);
  }, [clearTokens]);

  // ── Initialize ApiClient singleton ──────────────────────────────────────

  const apiClient = React.useMemo(
    () =>
      initApiClient({
        baseUrl: API_BASE_URL,
        getAccessToken,
        getRefreshToken,
        setTokens,
        onAuthFailure,
      }),
    [getAccessToken, getRefreshToken, setTokens, onAuthFailure],
  );

  // ── Session restoration on mount ────────────────────────────────────────

  React.useEffect(() => {
    let cancelled = false;

    async function restoreSession() {
      if (sessionStorage.getItem(RESTORE_BLOCKED_KEY)) {
        setIsLoading(false);
        return;
      }
      const storedRefresh = localStorage.getItem(REFRESH_TOKEN_KEY);
      if (!storedRefresh) {
        setIsLoading(false);
        return;
      }
      ownedRefreshTokenRef.current = storedRefresh;

      try {
        // Attempt to refresh the access token
        const tokens = await apiClient.refreshToken(storedRefresh);
        if (cancelled) return;
        if (localStorage.getItem(REFRESH_TOKEN_KEY) !== storedRefresh) {
          sessionStorage.setItem(RESTORE_BLOCKED_KEY, "1");
          ownedRefreshTokenRef.current = null;
          return;
        }

        setTokens(tokens.access_token, tokens.refresh_token);

        // Fetch admin profile
        const profile = await apiClient.getMe();
        if (cancelled) return;

        setAdmin(profile);
      } catch {
        // Refresh failed — session expired
        if (!cancelled) {
          clearTokens();
        }
      } finally {
        if (!cancelled) {
          setIsLoading(false);
        }
      }
    }

    restoreSession();
    return () => {
      cancelled = true;
    };
  }, [apiClient, setTokens, clearTokens]);

  // ── Login ───────────────────────────────────────────────────────────────

  const login = React.useCallback(
    async (credentials: LoginCredentials) => {
      const tokens = await apiClient.login(credentials);
      sessionStorage.removeItem(RESTORE_BLOCKED_KEY);
      clearSelectedTenant();
      setTokens(tokens.access_token, tokens.refresh_token);

      const profile = await apiClient.getMe();
      setAdmin(profile);
      return profile;
    },
    [apiClient, setTokens],
  );

  // ── Logout ──────────────────────────────────────────────────────────────

  const logout = React.useCallback(async () => {
    // Revoke this tab's token, never a replacement written by another tab.
    const refreshToken = ownedRefreshTokenRef.current;
    try {
      if (refreshToken) {
        await apiClient.logout(refreshToken);
      }
    } catch {
      // Local credentials are cleared, but a failed response does not prove
      // that the server revoked the session.
      sessionStorage.setItem("cri_logout_unconfirmed", "1");
    }
    clearTokens();
    // Clear in-memory query data before another account signs in.
    // eslint-disable-next-line @next/next/no-location-assign-relative-destination
    window.location.assign(`${process.env.NEXT_PUBLIC_BASE_PATH || ""}/login`);
  }, [apiClient, clearTokens]);

  // ── Context value ───────────────────────────────────────────────────────

  const value = React.useMemo<AuthContextValue>(
    () => ({
      admin,
      isAuthenticated: admin !== null,
      isLoading,
      apiClient,
      login,
      logout,
      endSession: onAuthFailure,
    }),
    [admin, isLoading, apiClient, login, logout, onAuthFailure],
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

// ---------------------------------------------------------------------------
// Hooks
// ---------------------------------------------------------------------------

export function useAuth(): AuthContextValue {
  const context = React.useContext(AuthContext);
  if (!context) {
    throw new Error("useAuth must be used within <AuthProvider>");
  }
  return context;
}

export function useApiClient(): ApiClient {
  return useAuth().apiClient;
}

export { ApiError };
