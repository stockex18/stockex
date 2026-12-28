"use client";

import { Suspense, useMemo, useState } from "react";
import { PageTourAuto } from "@/components/tour/PageTourAuto";
import { useQuery } from "@tanstack/react-query";
import { AlertCircle, ArrowDownUp, ArrowLeftRight, Gamepad2, Wallet as WalletIcon, Layers } from "lucide-react";
import { LedgerAPI, GamesAPI } from "@/lib/api";
import { PageHeader } from "@/components/common/PageHeader";
import { Pagination } from "@/components/common/Pagination";
import { Card, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { cn, formatINR, pnlColor } from "@/lib/utils";
import { ALL_GAME_IDS, GAME_META, SETTINGS_KEY } from "@/lib/games/ids";
import { ListSkeleton } from "@/components/common/Skeleton";
import { DateRangeBar, toIsoFrom, toIsoTo, type DateRange } from "@/components/common/DateRangeBar";

/** Newest entries per wallet the mixed "All" view can merge. */
const ALL_VIEW_MAX = 1000;

// game_key (GameSettings key) → human title, e.g. "niftyBracket" → "Nifty Bracket".
const GAME_KEY_TITLE: Record<string, string> = {};
for (const id of ALL_GAME_IDS) GAME_KEY_TITLE[SETTINGS_KEY[id]] = GAME_META[id].title;

// "funds" = the Deposits & Withdrawals tab: deposits, withdrawals, wallet
// transfers, admin adjustments, bonuses… (server-side list: FUNDS_TYPES in
// backend/app/api/v1/user/ledger.py). "trading" = every other trading-wallet
// entry. Both page on the server.
type Source = "all" | "trading" | "funds" | "games";

type UnifiedRow = {
  id: string;
  date: string;
  source: "trading" | "games";
  type: string;
  label: string;
  is_settlement: boolean;
  particulars: string;
  debit: number;
  credit: number;
  balance: number;
  // A move between the user's own wallets, shown as ONE row (the server folds
  // the two wallets' entries together): neutral amount, both balances after.
  transfer?: Transfer | null;
};

type Transfer = { from: string; to: string; amount: number; from_balance: number; to_balance: number };

const SOURCES: { id: Source; label: string; icon: any }[] = [
  { id: "all", label: "All", icon: Layers },
  { id: "trading", label: "Trading", icon: WalletIcon },
  { id: "funds", label: "Deposits & Withdrawals", icon: ArrowDownUp },
  { id: "games", label: "Games", icon: Gamepad2 },
];

/** Normalise one games-wallet ledger entry into the shared row shape. */
function gamesRowToUnified(r: any): UnifiedRow {
  const kind = String(r?.meta?.kind || "").toUpperCase();
  const amt = Number(r.amount) || 0;
  const isCredit = String(r.entry_type).toUpperCase() === "CREDIT";
  const gameTitle = r.game_key ? GAME_KEY_TITLE[r.game_key] || r.game_key : null;

  // Category label + type by the kind of games movement.
  let label = isCredit ? "Credit" : "Debit";
  let type = "GAMES";
  if (kind === "BET") {
    label = "Ticket";
    type = "GAMES_BET";
  } else if (kind === "WIN") {
    label = "Win";
    type = "GAMES_WIN";
  } else if (kind === "TRANSFER_IN") {
    label = "Transfer in";
    type = "GAMES_TXN";
  } else if (kind === "TRANSFER_OUT" || kind === "TRANSFER_OUT_REVERT") {
    label = "Transfer out";
    type = "GAMES_TXN";
  } else if (kind === "REFERRAL") {
    label = "Referral";
    type = "GAMES_WIN";
  }

  // Detail: prefix the game title so "which game" is obvious.
  const desc = r.description || label;
  const particulars = gameTitle ? `${gameTitle} · ${desc}` : desc;

  return {
    id: `g_${r.id}`,
    date: r.created_at,
    source: "games",
    type,
    label,
    is_settlement: false,
    particulars,
    debit: isCredit ? 0 : amt,
    credit: isCredit ? amt : 0,
    balance: Number(r.balance_after) || 0,
  };
}

export default function UserLedgerPage() {
  const [source, setSource] = useState<Source>("all");
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(50);

  // Date filter — same presets as Reports (Last 7 days … All time, Custom).
  // The ledger used to load only the last month (max 1,000 entries), so
  // anything older that Reports could show was missing here. Defaults to the
  // last 30 days, like Reports.
  const [range, setRange] = useState<DateRange>(() => {
    const to = new Date();
    const from = new Date();
    from.setDate(from.getDate() - 30);
    const iso = (d: Date) =>
      `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
    return { from: iso(from), to: iso(to) };
  });
  const dates = useMemo(() => ({ from_date: toIsoFrom(range.from), to_date: toIsoTo(range.to) }), [range]);

  // Trading entries come from the server one page at a time, so any amount of
  // history can be browsed. "All" mixes in the games wallet, so it loads the
  // newest `page × pageSize` of each (up to ALL_VIEW_MAX) and merges them.
  // Trading / Deposits & Withdrawals: one server page of that group.
  const serverPaged = source === "trading" || source === "funds";
  const group = source === "trading" || source === "funds" ? source : "all";
  const tradingPaging = serverPaged
    ? { skip: (page - 1) * pageSize, limit: pageSize }
    : { skip: 0, limit: Math.min(page * pageSize, ALL_VIEW_MAX) };
  const {
    data: tradingData,
    isFetching: tradingLoading,
    isError: tradingFailed,
    refetch: refetchTrading,
  } = useQuery({
    queryKey: ["ledger", dates, tradingPaging, group],
    queryFn: () => LedgerAPI.list({ ...dates, ...tradingPaging, group }),
    enabled: source !== "games",
    placeholderData: (prev) => prev,
  });
  // Games-wallet ledger — bets / wins / transfers in the same date window.
  const {
    data: gamesData,
    isFetching: gamesLoading,
    isError: gamesFailed,
    refetch: refetchGames,
  } = useQuery({
    queryKey: ["games", "ledger", "all", dates],
    queryFn: () => GamesAPI.ledger({ ...dates, limit: ALL_VIEW_MAX }),
    enabled: source === "all" || source === "games",
    placeholderData: (prev) => prev,
  });

  const tradingRows: UnifiedRow[] = useMemo(
    () =>
      ((tradingData?.rows ?? []) as any[]).map((r) => ({
        id: `t_${r.id}`,
        date: r.date,
        source: "trading" as const,
        type: r.type,
        label: r.label,
        is_settlement: !!r.is_settlement,
        particulars: r.particulars,
        debit: Number(r.debit) || 0,
        credit: Number(r.credit) || 0,
        balance: Number(r.balance) || 0,
        transfer: r.transfer
          ? {
              from: String(r.transfer.from),
              to: String(r.transfer.to),
              amount: Number(r.transfer.amount) || 0,
              from_balance: Number(r.transfer.from_balance) || 0,
              to_balance: Number(r.transfer.to_balance) || 0,
            }
          : null,
      })),
    [tradingData]
  );
  const gamesRows: UnifiedRow[] = useMemo(
    () => ((gamesData ?? []) as any[]).map(gamesRowToUnified),
    [gamesData]
  );

  const tradingTotal = Number(tradingData?.total ?? tradingRows.length);
  const totalEntries = serverPaged
    ? tradingTotal
    : source === "games"
      ? gamesRows.length
      : tradingTotal + gamesRows.length;

  // Trading / Deposits & Withdrawals: the server already sent exactly this
  // page. Games / All: sort newest first and cut this page out locally.
  const pagedRows = useMemo(() => {
    if (serverPaged) return tradingRows;
    const pick = source === "games" ? gamesRows : [...tradingRows, ...gamesRows];
    const sorted = [...pick].sort((a, b) => new Date(b.date).getTime() - new Date(a.date).getTime());
    const start = (page - 1) * pageSize;
    return sorted.slice(start, start + pageSize);
  }, [source, serverPaged, tradingRows, gamesRows, page, pageSize]);
  // "All" can only merge the newest ALL_VIEW_MAX of each wallet; past that,
  // point the user at the Trading / Games view, which pages without a limit.
  const allViewCapped = source === "all" && page * pageSize > ALL_VIEW_MAX && tradingTotal > ALL_VIEW_MAX;

  const isFetching = source === "games" ? gamesLoading : serverPaged ? tradingLoading : tradingLoading || gamesLoading;
  const hasData = source === "games" ? !!gamesData : serverPaged ? !!tradingData : !!tradingData || !!gamesData;

  // A failed call used to land on "No transactions yet." — the same screen an
  // account with no history gets. Say it plainly instead, and give the user
  // the one button that fixes it.
  const failed =
    source === "games" ? !!gamesFailed : serverPaged ? !!tradingFailed : !!tradingFailed || !!gamesFailed;
  const retry = () => {
    if (source !== "games") refetchTrading();
    if (source === "all" || source === "games") refetchGames();
  };

  // Games summary (tickets bought / winnings / current games balance).
  const gamesSummary = useMemo(() => {
    let tickets = 0;
    let won = 0;
    for (const r of gamesRows) {
      if (r.type === "GAMES_BET") tickets += r.debit;
      if (r.type === "GAMES_WIN") won += r.credit;
    }
    const balance = gamesRows.length ? gamesRows[0].balance : 0; // newest row's running balance
    return { tickets, won, balance };
  }, [gamesRows]);

  const totalSettlementBooked = Number(tradingData?.total_settlement_booked ?? 0);

  return (
    <div className="space-y-4">
      <Suspense fallback={null}>
        <PageTourAuto id="ledger" />
      </Suspense>
      <PageHeader title="Ledger" description={`${totalEntries.toLocaleString("en-IN")} entries`} />

      <DateRangeBar
        value={range}
        onChange={(r) => {
          setRange(r);
          setPage(1);
        }}
      />

      {/* Source selector — Trading account / Games wallet / All together. */}
      <div data-tour="lg-sources" className="flex flex-wrap gap-2">
        {SOURCES.map((s) => {
          const Icon = s.icon;
          const active = source === s.id;
          return (
            <button
              key={s.id}
              type="button"
              onClick={() => {
                setSource(s.id);
                setPage(1);
              }}
              className={cn(
                "inline-flex items-center gap-1.5 rounded-lg border px-3 py-1.5 text-xs font-semibold transition-colors",
                active
                  ? "border-primary bg-primary/10 text-primary"
                  : "border-border text-muted-foreground hover:border-primary/40 hover:text-foreground"
              )}
            >
              <Icon className="size-3.5" />
              {s.label}
            </button>
          );
        })}
      </div>

      {/* Summary cards — Trading and Deposits & Withdrawals each sum their
          own entries over the whole date window (opening / closing balance
          would not add up once the other tab's rows are taken out); Games
          shows tickets/winnings/balance. "All" hides them (two independent
          wallets don't share one running balance). */}
      {serverPaged && (
        <div
          className={cn(
            "grid grid-cols-2 gap-3",
            source === "trading" && totalSettlementBooked > 0 ? "md:grid-cols-4" : "md:grid-cols-3"
          )}
        >
          <SummaryCard
            label={source === "funds" ? "Money in" : "Credits"}
            value={formatINR(tradingData?.total_credit ?? 0)}
            valueClass="text-emerald-600 dark:text-emerald-400"
          />
          <SummaryCard
            label={source === "funds" ? "Money out" : "Debits"}
            value={formatINR(tradingData?.total_debit ?? 0)}
            valueClass="text-destructive"
          />
          <SummaryCard
            label="Net"
            value={formatINR((tradingData?.total_credit ?? 0) - (tradingData?.total_debit ?? 0))}
            valueClass={pnlColor((tradingData?.total_credit ?? 0) - (tradingData?.total_debit ?? 0))}
          />
          {source === "trading" && totalSettlementBooked > 0 && (
            <Card className="border-amber-500/40 bg-amber-500/10">
              <CardHeader className="pb-2">
                <CardDescription className="flex items-center gap-1.5 text-amber-700 dark:text-amber-300">
                  <AlertCircle className="size-3.5" /> Settlement booked
                </CardDescription>
                <CardTitle className="font-tabular text-xl font-bold text-amber-700 dark:text-amber-300">
                  {formatINR(totalSettlementBooked)}
                </CardTitle>
                <p className="pt-1 text-[10px] text-muted-foreground">Informational — not deducted from your balance.</p>
              </CardHeader>
            </Card>
          )}
        </div>
      )}
      {serverPaged && (
        <p className="text-[11px] text-muted-foreground">
          {source === "trading"
            ? "Deposits, withdrawals, wallet transfers and admin adjustments are in the Deposits & Withdrawals tab."
            : "Trade P&L, brokerage and charges are in the Trading tab."}{" "}
          Balance shows your wallet balance after each entry
          {source === "funds" ? "; a transfer between your wallets shows both wallets' balance." : "."}
        </p>
      )}
      {source === "games" && (
        <div className="grid grid-cols-3 gap-3">
          <SummaryCard label="Games balance" value={formatINR(gamesSummary.balance)} />
          <SummaryCard label="Tickets bought" value={formatINR(gamesSummary.tickets)} valueClass="text-destructive" />
          <SummaryCard label="Winnings" value={formatINR(gamesSummary.won)} valueClass="text-emerald-600 dark:text-emerald-400" />
        </div>
      )}

      {failed && (
        <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs">
          <span className="flex items-center gap-1.5 text-destructive">
            <AlertCircle className="size-3.5 shrink-0" />
            Could not load your ledger{pagedRows.length > 0 ? " fully" : ""}. Nothing is missing from your
            account — this is a connection problem.
          </span>
          <button
            type="button"
            onClick={retry}
            disabled={isFetching}
            className="rounded-md border border-destructive/50 px-2.5 py-1 font-semibold text-destructive transition-colors hover:bg-destructive/15 disabled:opacity-50"
          >
            {isFetching ? "Retrying…" : "Retry"}
          </button>
        </div>
      )}

      {allViewCapped && (
        <p className="text-[11px] text-muted-foreground">
          The All view shows the newest {ALL_VIEW_MAX.toLocaleString("en-IN")} entries. Choose Trading to
          page further back.
        </p>
      )}

      {isFetching && !hasData ? (
        <div className="overflow-hidden rounded-lg border border-border">
          <ListSkeleton rows={7} />
        </div>
      ) : pagedRows.length === 0 ? (
        failed ? null : (
          <div data-tour="lg-list" className="rounded-lg border border-border p-8 text-center text-xs text-muted-foreground">
            {source === "games"
              ? "No games activity yet."
              : source === "funds"
                ? "No deposits, withdrawals or transfers in this period."
                : "No transactions yet."}
          </div>
        )
      ) : (
        <>
          {/* Mobile (< md): stacked cards. */}
          <div data-tour="lg-list" className="space-y-2 md:hidden">
            {pagedRows.map((r) => (
              <LedgerCardMobile key={r.id} row={r} showSource={source === "all"} />
            ))}
          </div>

          {/* Desktop (md+): full table. */}
          <div data-tour="lg-list" className="hidden overflow-x-auto rounded-lg border border-border md:block">
            <table className="w-full text-sm">
              <thead className="bg-muted/40 text-[11px] uppercase tracking-wider text-muted-foreground">
                <tr>
                  <th className="px-3 py-2 text-left font-semibold">Date</th>
                  {source === "all" && <th className="px-3 py-2 text-left font-semibold">Wallet</th>}
                  <th className="px-3 py-2 text-left font-semibold">Category</th>
                  <th className="px-3 py-2 text-left font-semibold">Detail</th>
                  <th className="px-3 py-2 text-right font-semibold">Debit</th>
                  <th className="px-3 py-2 text-right font-semibold">Credit</th>
                  <th className="px-3 py-2 text-right font-semibold">Balance</th>
                </tr>
              </thead>
              <tbody>
                {pagedRows.map((r) => (
                  <LedgerRowView key={r.id} row={r} showSource={source === "all"} />
                ))}
              </tbody>
            </table>
          </div>
        </>
      )}
      <div data-tour="lg-pages">
        <Pagination
          page={page}
          pageSize={pageSize}
          total={source === "all" ? Math.min(totalEntries, ALL_VIEW_MAX) : totalEntries}
          onPageChange={setPage}
          onPageSizeChange={(n) => {
            setPageSize(n);
            setPage(1);
          }}
          pageSizeOptions={[25, 50, 100, 200]}
        />
      </div>
    </div>
  );
}

function SummaryCard({ label, value, valueClass }: { label: string; value: string; valueClass?: string }) {
  return (
    <Card>
      <CardHeader className="pb-2">
        <CardDescription>{label}</CardDescription>
        <CardTitle className={cn("font-tabular text-xl", valueClass)}>{value}</CardTitle>
      </CardHeader>
    </Card>
  );
}

function SourceBadge({ source }: { source: "trading" | "games" }) {
  return (
    <span
      className={cn(
        "inline-flex items-center gap-1 rounded-full px-1.5 py-0.5 text-[9px] font-bold uppercase tracking-wide",
        source === "games"
          ? "bg-violet-500/15 text-violet-600 dark:text-violet-300"
          : "bg-sky-500/15 text-sky-600 dark:text-sky-300"
      )}
    >
      {source === "games" ? <Gamepad2 className="size-2.5" /> : <WalletIcon className="size-2.5" />}
      {source === "games" ? "Games" : "Trading"}
    </span>
  );
}

function LedgerRowView({ row, showSource }: { row: UnifiedRow; showSource: boolean }) {
  const isSettlement = row.is_settlement;
  const isPnl = row.type === "PNL";
  const isWin = row.type === "GAMES_WIN";
  const isBet = row.type === "GAMES_BET";
  const pnlSign = isPnl ? (row.credit > 0 ? 1 : -1) : isWin ? 1 : isBet ? -1 : 0;

  return (
    <tr
      className={cn(
        "border-t border-border/60 transition-colors hover:bg-muted/15",
        isSettlement && "bg-amber-500/10 hover:bg-amber-500/15"
      )}
    >
      <td className="whitespace-nowrap px-3 py-2 font-tabular text-xs text-muted-foreground">
        {new Date(row.date).toLocaleString()}
      </td>
      {showSource && (
        <td className="px-3 py-2">
          <SourceBadge source={row.source} />
        </td>
      )}
      <td className="px-3 py-2">
        <CategoryPill label={row.label} isSettlement={isSettlement} pnlSign={pnlSign} />
      </td>
      <td className="px-3 py-2 text-xs">
        <span
          className={cn("block max-w-[420px] truncate", isSettlement && "font-semibold text-amber-700 dark:text-amber-300")}
          title={row.particulars}
        >
          {row.particulars}
        </span>
      </td>
      {row.transfer ? (
        // Money moved between the user's own wallets: neither a debit nor a
        // credit to them overall, so one neutral amount across both columns.
        <td colSpan={2} className="whitespace-nowrap px-3 py-2 text-right font-tabular tabular-nums text-sky-600 dark:text-sky-300">
          <span className="inline-flex items-center gap-1">
            <ArrowLeftRight className="size-3.5" />
            {formatINR(row.transfer.amount)}
          </span>
        </td>
      ) : (
        <>
          <td
            className={cn(
              "whitespace-nowrap px-3 py-2 text-right font-tabular tabular-nums",
              row.debit > 0 && "text-destructive",
              isSettlement && row.debit > 0 && "font-bold"
            )}
          >
            {row.debit > 0 ? formatINR(row.debit) : ""}
          </td>
          <td className={cn("whitespace-nowrap px-3 py-2 text-right font-tabular tabular-nums", row.credit > 0 && "text-emerald-600 dark:text-emerald-400")}>
            {row.credit > 0 ? formatINR(row.credit) : ""}
          </td>
        </>
      )}
      <td className="whitespace-nowrap px-3 py-2 text-right font-tabular tabular-nums font-semibold">
        {row.transfer ? <TransferBalances t={row.transfer} /> : formatINR(row.balance)}
      </td>
    </tr>
  );
}

function LedgerCardMobile({ row, showSource }: { row: UnifiedRow; showSource: boolean }) {
  const isSettlement = row.is_settlement;
  const isPnl = row.type === "PNL";
  const isWin = row.type === "GAMES_WIN";
  const isBet = row.type === "GAMES_BET";
  const pnlSign = isPnl ? (row.credit > 0 ? 1 : -1) : isWin ? 1 : isBet ? -1 : 0;

  const isDebit = row.debit > 0;
  const amount = isDebit ? row.debit : row.credit;
  const hasAmount = amount > 0;

  return (
    <div className={cn("rounded-xl border border-border/60 bg-card p-3", isSettlement && "border-amber-500/40 bg-amber-500/10")}>
      <div className="flex items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-1.5">
          {showSource && <SourceBadge source={row.source} />}
          <CategoryPill label={row.label} isSettlement={isSettlement} pnlSign={pnlSign} />
        </div>
        <span className="shrink-0 font-tabular text-[10px] text-muted-foreground">{new Date(row.date).toLocaleString()}</span>
      </div>

      <p className={cn("mt-2 text-xs leading-snug text-foreground/90", isSettlement && "font-semibold text-amber-700 dark:text-amber-300")}>
        {row.particulars}
      </p>

      <div className="mt-2.5 flex items-end justify-between border-t border-border/50 pt-2">
        {row.transfer ? (
          <div className="inline-flex items-center gap-1 font-tabular text-base font-semibold tabular-nums text-sky-600 dark:text-sky-300">
            <ArrowLeftRight className="size-4" />
            {formatINR(row.transfer.amount)}
          </div>
        ) : (
          <div
            className={cn(
              "font-tabular text-base font-semibold tabular-nums",
              !hasAmount && "text-muted-foreground",
              hasAmount && isDebit && "text-destructive",
              hasAmount && !isDebit && "text-emerald-600 dark:text-emerald-400"
            )}
          >
            {hasAmount ? `${isDebit ? "−" : "+"}${formatINR(amount)}` : "—"}
          </div>
        )}
        <div className="text-right">
          <div className="text-[10px] uppercase tracking-wide text-muted-foreground">Balance</div>
          {row.transfer ? (
            <TransferBalances t={row.transfer} />
          ) : (
            <div className="font-tabular text-sm font-semibold tabular-nums">{formatINR(row.balance)}</div>
          )}
        </div>
      </div>
    </div>
  );
}

/** Both wallets' balances after a transfer, e.g. "Main 0.00" / "MCX 1,14,149.11". */
function TransferBalances({ t }: { t: Transfer }) {
  return (
    <div className="space-y-0.5 text-right font-tabular text-xs font-semibold tabular-nums">
      <div>
        <span className="mr-1 text-[10px] font-normal uppercase text-muted-foreground">{t.from}</span>
        {formatINR(t.from_balance)}
      </div>
      <div>
        <span className="mr-1 text-[10px] font-normal uppercase text-muted-foreground">{t.to}</span>
        {formatINR(t.to_balance)}
      </div>
    </div>
  );
}

function CategoryPill({ label, isSettlement, pnlSign }: { label: string; isSettlement: boolean; pnlSign: number }) {
  let cls = "inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide";
  if (isSettlement) {
    cls += " bg-amber-500/20 text-amber-700 dark:text-amber-300";
  } else if (pnlSign > 0) {
    cls += " bg-emerald-500/15 text-emerald-700 dark:text-emerald-300";
  } else if (pnlSign < 0) {
    cls += " bg-rose-500/15 text-rose-700 dark:text-rose-300";
  } else {
    cls += " bg-muted text-muted-foreground";
  }
  return <span className={cls}>{label}</span>;
}
