"use client";

/**
 * Segment Settings → Games (super admin only).
 *
 * One switch for everyone and one per client (operator, 22 Dec: "globally on
 * ya off ... user wise bhi"). Off for everyone = no user can play any game.
 * Off for a user = that user cannot place a game bet and their app shows the
 * games as closed. A user's own switch only matters while games are on for
 * everyone.
 */

import { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { Loader2, Search } from "lucide-react";
import { AdminGamesAPI } from "@/lib/api";
import { Input } from "@/components/ui/input";
import { cn } from "@/lib/utils";

const KEY = ["admin", "games-user-access"];

function OnOff({
  on,
  busy,
  label,
  onClick,
  big,
}: {
  on: boolean;
  busy?: boolean;
  label: string;
  onClick: () => void;
  big?: boolean;
}) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={on}
      aria-label={label}
      disabled={busy}
      onClick={onClick}
      className={cn(
        "inline-flex items-center justify-center gap-1.5 rounded-full border font-bold transition-colors disabled:opacity-60",
        big ? "min-w-[6rem] px-4 py-2 text-sm" : "min-w-[4.5rem] px-3 py-1 text-xs",
        on ? "border-buy/40 bg-buy/15 text-buy hover:bg-buy/25" : "border-sell/40 bg-sell/15 text-sell hover:bg-sell/25",
      )}
    >
      {busy && <Loader2 className="size-3 animate-spin" />}
      {on ? "ON" : "OFF"}
    </button>
  );
}

export function GamesAccessPanel() {
  const qc = useQueryClient();
  const [q, setQ] = useState("");
  const { data, isLoading, isError, error } = useQuery({ queryKey: KEY, queryFn: () => AdminGamesAPI.userAccess() });

  const all = useMutation({
    mutationFn: (on: boolean) => AdminGamesAPI.toggleAll(on),
    onSuccess: (_r, on) => {
      toast.success(on ? "Games are ON for all users" : "Games are OFF for all users");
      qc.invalidateQueries({ queryKey: KEY });
    },
    onError: (e: any) => toast.error(e?.message || "Could not change the games switch"),
  });
  const one = useMutation({
    mutationFn: (v: { id: string; on: boolean; who: string }) => AdminGamesAPI.setUserAccess(v.id, v.on),
    onSuccess: (_r, v) => {
      toast.success(`Games ${v.on ? "ON" : "OFF"} for ${v.who}`);
      qc.invalidateQueries({ queryKey: KEY });
    },
    onError: (e: any) => toast.error(e?.message || "Could not change this user's games"),
  });

  const globalOn = data?.games_enabled !== false;
  const users: any[] = data?.users || [];
  const shown = useMemo(() => {
    const n = q.trim().toLowerCase();
    if (!n) return users;
    return users.filter(
      (u) => String(u.user_code || "").toLowerCase().includes(n) || String(u.full_name || "").toLowerCase().includes(n),
    );
  }, [users, q]);
  const offCount = users.filter((u) => !u.games_enabled).length;

  if (isError) {
    return (
      <div className="rounded-xl border border-sell/40 bg-sell/10 p-4 text-sm text-sell">
        {(error as any)?.message || "Could not load the games settings"}
      </div>
    );
  }

  return (
    <div className="space-y-4">
      {/* Everyone */}
      <div className="flex flex-col gap-3 rounded-xl border border-border bg-card p-4 sm:flex-row sm:items-center sm:justify-between">
        <div>
          <div className="font-semibold">Games for all users</div>
          <p className="mt-0.5 text-xs text-muted-foreground">
            OFF = no user can play any game. Each user&apos;s own switch below works only while this is ON.
          </p>
        </div>
        {isLoading ? (
          <Loader2 className="size-5 animate-spin text-muted-foreground" />
        ) : (
          <OnOff
            big
            on={globalOn}
            busy={all.isPending}
            label="Games for all users"
            onClick={() => all.mutate(!globalOn)}
          />
        )}
      </div>

      {/* Each user */}
      <div className="rounded-xl border border-border bg-card">
        <div className="flex flex-col gap-2 border-b border-border p-3 sm:flex-row sm:items-center sm:justify-between">
          <div className="text-sm">
            <span className="font-semibold">Users</span>
            <span className="ml-2 text-xs text-muted-foreground">
              {users.length} users · {offCount} off
            </span>
          </div>
          <div className="relative w-full sm:w-64">
            <Search className="pointer-events-none absolute left-2.5 top-1/2 size-4 -translate-y-1/2 text-muted-foreground" />
            <Input
              value={q}
              onChange={(e) => setQ(e.target.value)}
              placeholder="Search code or name"
              className="h-9 pl-8"
            />
          </div>
        </div>

        {!globalOn && (
          <p className="border-b border-border bg-sell/10 px-3 py-2 text-xs text-sell">
            Games are OFF for all users, so nobody can play right now — whatever each switch below says.
          </p>
        )}

        <div className="overflow-x-auto">
          <table className="w-full min-w-[34rem] text-sm">
            <thead>
              <tr className="border-b border-border text-[11px] uppercase tracking-wider text-muted-foreground">
                <th className="px-3 py-2 text-left font-medium">User</th>
                <th className="px-3 py-2 text-left font-medium">Admin</th>
                <th className="px-3 py-2 text-left font-medium">Status</th>
                <th className="px-3 py-2 text-right font-medium">Games</th>
              </tr>
            </thead>
            <tbody className={cn(!globalOn && "opacity-60")}>
              {isLoading && (
                <tr>
                  <td colSpan={4} className="py-6 text-center text-muted-foreground">Loading…</td>
                </tr>
              )}
              {!isLoading && shown.length === 0 && (
                <tr>
                  <td colSpan={4} className="py-6 text-center text-muted-foreground">No users found.</td>
                </tr>
              )}
              {shown.map((u) => {
                const who = u.full_name || u.user_code;
                return (
                  <tr key={u.id} className="border-b border-border/40">
                    <td className="px-3 py-2">
                      <div className="font-medium">{u.full_name || "—"}</div>
                      <div className="flex items-center gap-1.5 font-mono text-xs text-muted-foreground">
                        {u.user_code}
                        {u.is_demo && (
                          <span className="rounded bg-muted px-1 py-0.5 font-sans text-[10px] font-bold uppercase">Demo</span>
                        )}
                      </div>
                    </td>
                    <td className="px-3 py-2 text-muted-foreground">{u.admin}</td>
                    <td className="px-3 py-2 text-xs text-muted-foreground">{u.status}</td>
                    <td className="px-3 py-2 text-right">
                      <OnOff
                        on={!!u.games_enabled}
                        busy={one.isPending && one.variables?.id === u.id}
                        label={`Games for ${who}`}
                        onClick={() => one.mutate({ id: u.id, on: !u.games_enabled, who })}
                      />
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  );
}
