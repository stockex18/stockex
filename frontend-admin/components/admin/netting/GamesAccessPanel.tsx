"use client";

/**
 * Games ON/OFF, operator 22 Dec.
 *
 *   Segment Settings → Games           super admin: games for everyone, and each
 *                                      game for everyone. Admin / broker: the
 *                                      same for their own pool.
 *   Segment Settings → Users → Games   UserGamesPanel: one user's games, all of
 *                                      them or one by one (anyone whose pool the
 *                                      user is in).
 *
 * A game plays only when every switch above the user is ON: the super admin's,
 * their admin's pool, each broker's pool above them, and their own.
 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { Loader2 } from "lucide-react";
import { AdminGamesAPI } from "@/lib/api";
import { canEdit, isSuperAdmin } from "@/lib/permissions";
import { cn } from "@/lib/utils";
import { useAdminAuthStore } from "@/stores/authStore";

export const GAME_LABELS: Record<string, string> = {
  niftyUpDown: "Nifty Up/Down",
  btcUpDown: "BTC Up/Down",
  niftyNumber: "Nifty Number",
  btcNumber: "BTC Number",
  niftyBracket: "Nifty Bracket",
  niftyJackpot: "Nifty Jackpot",
  btcJackpot: "BTC Jackpot",
};
const GAME_ORDER = Object.keys(GAME_LABELS);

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
        "inline-flex shrink-0 items-center justify-center gap-1.5 rounded-full border font-bold transition-colors disabled:opacity-60",
        big ? "min-w-[6rem] px-4 py-2 text-sm" : "min-w-[4.5rem] px-3 py-1 text-xs",
        on ? "border-buy/40 bg-buy/15 text-buy hover:bg-buy/25" : "border-sell/40 bg-sell/15 text-sell hover:bg-sell/25",
      )}
    >
      {busy && <Loader2 className="size-3 animate-spin" />}
      {on ? "ON" : "OFF"}
    </button>
  );
}

function Row({ title, note, children }: { title: string; note?: string; children: React.ReactNode }) {
  return (
    <div className="flex items-center justify-between gap-3 border-b border-border/40 px-4 py-3 last:border-b-0">
      <div className="min-w-0">
        <div className="font-medium">{title}</div>
        {note && <div className="text-xs text-muted-foreground">{note}</div>}
      </div>
      {children}
    </div>
  );
}

function Failed({ error }: { error: unknown }) {
  return (
    <div className="rounded-xl border border-sell/40 bg-sell/10 p-4 text-sm text-sell">
      {(error as any)?.message || "Could not load the games settings"}
    </div>
  );
}

// ── Segment Settings → Games ──────────────────────────────────────────
export function GamesAccessPanel() {
  const admin = useAdminAuthStore((st) => st.admin);
  return isSuperAdmin(admin) ? <PlatformGamesPanel /> : <PoolGamesPanel />;
}

const PLATFORM_KEY = ["admin", "games-switches"];

function PlatformGamesPanel() {
  const qc = useQueryClient();
  const { data, isLoading, isError, error } = useQuery({ queryKey: PLATFORM_KEY, queryFn: AdminGamesAPI.settings });
  const done = () => qc.invalidateQueries({ queryKey: PLATFORM_KEY });

  const all = useMutation({
    mutationFn: (on: boolean) => AdminGamesAPI.toggleAll(on),
    onSuccess: (_r, on) => {
      toast.success(on ? "Games are ON for all users" : "Games are OFF for all users");
      done();
    },
    onError: (e: any) => toast.error(e?.message || "Could not change the games switch"),
  });
  const game = useMutation({
    mutationFn: (v: { key: string; on: boolean }) => AdminGamesAPI.toggleGame(v.key, v.on),
    onSuccess: (_r, v) => {
      toast.success(`${GAME_LABELS[v.key] || v.key} ${v.on ? "ON" : "OFF"} for all users`);
      done();
    },
    onError: (e: any) => toast.error(e?.message || "Could not change this game"),
  });

  if (isError) return <Failed error={error} />;
  const globalOn = data?.games_enabled !== false;
  const games = data?.games || {};

  return (
    <div className="space-y-4">
      <div className="flex flex-col gap-3 rounded-xl border border-border bg-card p-4 sm:flex-row sm:items-center sm:justify-between">
        <div>
          <div className="font-semibold">Games for all users</div>
          <p className="mt-0.5 text-xs text-muted-foreground">
            OFF = no user can play any game, whatever the switches below say.
          </p>
        </div>
        {isLoading ? (
          <Loader2 className="size-5 animate-spin text-muted-foreground" />
        ) : (
          <OnOff big on={globalOn} busy={all.isPending} label="Games for all users" onClick={() => all.mutate(!globalOn)} />
        )}
      </div>

      <div className={cn("rounded-xl border border-border bg-card", !globalOn && "opacity-60")}>
        <div className="border-b border-border px-4 py-3">
          <div className="font-semibold">Each game, for all users</div>
          <p className="text-xs text-muted-foreground">
            For one user only: Users tab → pick the user → Games.
          </p>
        </div>
        {isLoading ? (
          <div className="py-6 text-center text-sm text-muted-foreground">Loading…</div>
        ) : (
          GAME_ORDER.map((key) => {
            const on = games[key]?.enabled !== false;
            return (
              <Row key={key} title={GAME_LABELS[key]}>
                <OnOff
                  on={on}
                  busy={game.isPending && game.variables?.key === key}
                  label={`${GAME_LABELS[key]} for all users`}
                  onClick={() => game.mutate({ key, on: !on })}
                />
              </Row>
            );
          })
        )}
      </div>
    </div>
  );
}

// ── Shared: one node's switches (a pool, or a user) ───────────────────
// `data` is the backend's _games_view: platform_enabled, above_enabled,
// enabled, games[{key, platform_enabled, above_enabled, enabled}].
type View = {
  platform_enabled: boolean;
  above_enabled: boolean;
  enabled: boolean;
  games: { key: string; platform_enabled: boolean; above_enabled: boolean; enabled: boolean }[];
};

function GamesSwitches({
  data,
  title,
  who,
  readOnly,
  busy,
  onSet,
}: {
  data: View;
  title: string;
  who: string;
  readOnly: boolean;
  busy: (game?: string) => boolean;
  onSet: (v: { enabled: boolean; game?: string }) => void;
}) {
  const allOn = !!data.enabled;
  const stoppedAbove = !data.platform_enabled
    ? "Games are OFF for all users (super admin)"
    : !data.above_enabled
      ? "Games are OFF from above (super admin, admin or broker)"
      : null;
  return (
    <div className="space-y-3">
      {stoppedAbove && (
        <p className="rounded-lg border border-sell/40 bg-sell/10 px-3 py-2 text-xs text-sell">
          {stoppedAbove}, so {who} cannot play right now, whatever is set here.
        </p>
      )}
      {readOnly && (
        <p className="rounded-lg border border-border bg-muted/30 px-3 py-2 text-xs text-muted-foreground">
          View only — you need edit access to Segment Settings to change these.
        </p>
      )}
      <div className="flex items-center justify-between gap-3 rounded-xl border border-border bg-card p-4">
        <div>
          <div className="font-semibold">{title}</div>
          <p className="text-xs text-muted-foreground">OFF = no game for {who}.</p>
        </div>
        <OnOff
          big
          on={allOn}
          busy={busy()}
          label={title}
          onClick={() => !readOnly && onSet({ enabled: !allOn })}
        />
      </div>
      <div className={cn("rounded-xl border border-border bg-card", !allOn && "opacity-60")}>
        {data.games.map((g) => (
          <Row
            key={g.key}
            title={GAME_LABELS[g.key] || g.key}
            note={
              !g.platform_enabled
                ? "OFF for all users (super admin)"
                : !g.above_enabled
                  ? "OFF by the pool above (admin / broker)"
                  : undefined
            }
          >
            <OnOff
              on={!!g.enabled}
              busy={busy(g.key)}
              label={`${GAME_LABELS[g.key] || g.key} for ${who}`}
              onClick={() => !readOnly && onSet({ game: g.key, enabled: !g.enabled })}
            />
          </Row>
        ))}
      </div>
    </div>
  );
}

function useSwitch(
  key: unknown[],
  send: (v: { enabled: boolean; game?: string }) => Promise<unknown>,
  who: string,
) {
  const qc = useQueryClient();
  const m = useMutation({
    mutationFn: send,
    onSuccess: (_r, v) => {
      const what = v.game ? GAME_LABELS[v.game] || v.game : "Games";
      toast.success(`${what} ${v.enabled ? "ON" : "OFF"} for ${who}`);
      qc.invalidateQueries({ queryKey: key });
    },
    onError: (e: any) => toast.error(e?.message || "Could not change the games switch"),
  });
  const busy = (game?: string) => m.isPending && (m.variables?.game ?? undefined) === game;
  return { set: m.mutate, busy };
}

// ── Segment Settings → Games for an admin / broker: their own pool ─────
function PoolGamesPanel() {
  const admin = useAdminAuthStore((st) => st.admin);
  const key = ["admin", "games-pool"];
  const { data, isLoading, isError, error } = useQuery({ queryKey: key, queryFn: AdminGamesAPI.pool });
  const { set, busy } = useSwitch(key, AdminGamesAPI.setPool, "your pool");
  if (isError) return <Failed error={error} />;
  if (isLoading || !data) return <div className="py-6 text-center text-sm text-muted-foreground">Loading…</div>;
  return (
    <div className="space-y-2">
      <p className="text-xs text-muted-foreground">
        Your pool = every user under you. For one user only: Users tab → pick the user → Games.
      </p>
      <GamesSwitches
        data={data}
        title="Games for my pool"
        who="your users"
        readOnly={!canEdit(admin, "segment_settings")}
        busy={busy}
        onSet={set}
      />
    </div>
  );
}

// ── Segment Settings → Users → Games: one user ────────────────────────
export function UserGamesPanel({ user }: { user: { id: string; user_code?: string; full_name?: string } }) {
  const admin = useAdminAuthStore((st) => st.admin);
  const key = ["admin", "user-games", user.id];
  const who = user.full_name || user.user_code || "this user";
  const { data, isLoading, isError, error } = useQuery({ queryKey: key, queryFn: () => AdminGamesAPI.userGames(user.id) });
  const { set, busy } = useSwitch(key, (v) => AdminGamesAPI.setUserGames(user.id, v), who);
  if (isError) return <Failed error={error} />;
  if (isLoading || !data) return <div className="py-6 text-center text-sm text-muted-foreground">Loading…</div>;
  return (
    <GamesSwitches
      data={data}
      title={`All games for ${who}`}
      who={who}
      readOnly={!isSuperAdmin(admin) && !canEdit(admin, "segment_settings")}
      busy={busy}
      onSet={set}
    />
  );
}
