"use client";

import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { Check, Download, Loader2, RotateCcw, Search, Settings2, Users2, X } from "lucide-react";
import {
  TradeMatchAPI,
  type TradeMatchRow,
  type TradeMatchRules,
  type TradeMatchSeverity,
  type TradeMatchStatus,
} from "@/lib/api";
import { Input } from "@/components/ui/input";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { PageHeader } from "@/components/common/PageHeader";
import { useMarkTradeMatchesSeen } from "@/components/admin/TradeMatchBadge";
import { cn } from "@/lib/utils";

const num = (n: number | null | undefined, dp = 2) =>
  n == null
    ? "—"
    : Number(n).toLocaleString("en-IN", { minimumFractionDigits: dp, maximumFractionDigits: dp });

function today() {
  const d = new Date();
  return new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 10);
}

const timeIST = (iso: string) =>
  new Date(iso).toLocaleString("en-IN", {
    timeZone: "Asia/Kolkata",
    day: "2-digit",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  });

const clockIST = (iso: string) =>
  new Date(iso).toLocaleTimeString("en-IN", {
    timeZone: "Asia/Kolkata",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  });

type Tab = "NEW" | "HIGH" | "MEDIUM" | "REVIEWED" | "DISMISSED" | "ALL";
const TABS: { key: Tab; label: string }[] = [
  { key: "NEW", label: "New" },
  { key: "HIGH", label: "High" },
  { key: "MEDIUM", label: "Medium" },
  { key: "REVIEWED", label: "Reviewed" },
  { key: "DISMISSED", label: "Dismissed" },
  { key: "ALL", label: "All" },
];

function tabFilter(t: Tab): { severity?: TradeMatchSeverity; status?: TradeMatchStatus } {
  if (t === "HIGH" || t === "MEDIUM") return { severity: t };
  if (t === "NEW" || t === "REVIEWED" || t === "DISMISSED") return { status: t };
  return {};
}

function SeverityPill({ s }: { s: TradeMatchSeverity }) {
  return (
    <span
      className={cn(
        "rounded px-1.5 py-0.5 text-[10px] font-bold",
        s === "HIGH" ? "bg-destructive/15 text-destructive" : "bg-amber-500/15 text-amber-500",
      )}
      title={
        s === "HIGH"
          ? "Clients on opposite sides: one bought while another sold"
          : "All clients on the same side"
      }
    >
      {s}
    </span>
  );
}

function StatusPill({ s }: { s: TradeMatchStatus }) {
  return (
    <span
      className={cn(
        "rounded px-1.5 py-0.5 text-[10px] font-bold",
        s === "NEW" && "bg-primary/15 text-primary",
        s === "REVIEWED" && "bg-muted text-foreground",
        s === "DISMISSED" && "bg-muted text-muted-foreground",
      )}
    >
      {s}
    </span>
  );
}

/** One alert: the contract, then one line per client's trade. */
function AlertCard({ r }: { r: TradeMatchRow }) {
  const qc = useQueryClient();
  const [note, setNote] = useState(r.note ?? "");
  useEffect(() => setNote(r.note ?? ""), [r.note]);

  const review = useMutation({
    mutationFn: (body: { status?: TradeMatchStatus; note?: string }) => TradeMatchAPI.review(r.id, body),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["trade-matches"] }),
    onError: (e: any) => toast.error(e?.message || "Could not save"),
  });

  return (
    <div
      className={cn(
        "rounded-lg border p-3",
        r.severity === "HIGH" ? "border-destructive/40" : "border-border",
        r.status !== "NEW" && "opacity-75",
      )}
    >
      <div className="flex flex-wrap items-center gap-2">
        <SeverityPill s={r.severity} />
        <StatusPill s={r.status} />
        <span className="font-semibold">{r.symbol}</span>
        <span className="text-xs text-muted-foreground">{r.exchange}</span>
        <span className="text-xs text-muted-foreground">
          · {r.client_count} clients · within {num(r.span_sec, 0)} s · {timeIST(r.first_at)} IST
        </span>
        <div className="ml-auto flex items-center gap-1.5">
          {r.status !== "REVIEWED" && (
            <Button
              size="sm"
              variant="outline"
              disabled={review.isPending}
              onClick={() => review.mutate({ status: "REVIEWED", note })}
            >
              <Check /> Reviewed
            </Button>
          )}
          {r.status !== "DISMISSED" && (
            <Button
              size="sm"
              variant="ghost"
              disabled={review.isPending}
              onClick={() => review.mutate({ status: "DISMISSED", note })}
            >
              <X /> Dismiss
            </Button>
          )}
          {r.status !== "NEW" && (
            <Button
              size="sm"
              variant="ghost"
              disabled={review.isPending}
              onClick={() => review.mutate({ status: "NEW" })}
              title="Mark as new again"
            >
              <RotateCcw />
            </Button>
          )}
        </div>
      </div>

      <div className="mt-2 overflow-x-auto">
        <table className="w-full min-w-[760px] text-sm">
          <thead>
            <tr className="border-b border-border text-[11px] uppercase tracking-wide text-muted-foreground">
              <th className="py-1 text-left font-medium">Time (IST)</th>
              <th className="py-1 text-right font-medium">+ sec</th>
              <th className="py-1 pl-4 text-left font-medium">Client</th>
              <th className="py-1 text-left font-medium">Under</th>
              <th className="py-1 text-left font-medium">Side</th>
              <th className="py-1 text-right font-medium">Qty</th>
              <th className="py-1 text-right font-medium">Price</th>
              <th className="py-1 pl-4 text-left font-medium">Trade no.</th>
            </tr>
          </thead>
          <tbody>
            {r.legs.map((lg) => (
              <tr key={lg.trade_id} className="border-b border-border/40 last:border-0">
                <td className="py-1 font-mono text-[12px]">{clockIST(lg.executed_at)}</td>
                <td className="py-1 text-right font-tabular text-muted-foreground">
                  {lg.offset_sec ? `+${num(lg.offset_sec, 1)}` : "0"}
                </td>
                <td className="py-1 pl-4">
                  <span className="font-medium">{lg.user_code}</span>{" "}
                  <span className="text-[11px] text-muted-foreground">{lg.user_name}</span>
                </td>
                <td className="py-1 text-[12px] text-muted-foreground">
                  {lg.owner_kind === "Direct" ? "Direct" : `${lg.owner_kind}: ${lg.owner_name}`}
                </td>
                <td
                  className={cn(
                    "py-1 font-semibold",
                    lg.action === "BUY" ? "text-emerald-500" : "text-red-500",
                  )}
                >
                  {lg.action}
                </td>
                <td className="py-1 text-right font-tabular">{lg.quantity}</td>
                <td className="py-1 text-right font-tabular">{num(lg.price)}</td>
                <td className="py-1 pl-4 font-mono text-[11px] text-muted-foreground">{lg.trade_number}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      <div className="mt-2 flex flex-wrap items-center gap-2">
        <Input
          value={note}
          onChange={(e) => setNote(e.target.value)}
          placeholder="Note (optional)"
          className="h-8 max-w-md flex-1 text-xs"
          maxLength={1000}
        />
        {note !== (r.note ?? "") && (
          <Button size="sm" variant="outline" disabled={review.isPending} onClick={() => review.mutate({ note })}>
            Save note
          </Button>
        )}
        {r.reviewed_by && (
          <span className="text-[11px] text-muted-foreground">
            {r.status === "DISMISSED" ? "Dismissed" : "Reviewed"} by {r.reviewed_by}
            {r.reviewed_at ? ` · ${timeIST(r.reviewed_at)}` : ""}
          </span>
        )}
      </div>
    </div>
  );
}

/** The rules the detector runs on. Saved rules apply to trades judged from then on. */
function RulesCard() {
  const qc = useQueryClient();
  const { data } = useQuery({ queryKey: ["trade-matches", "rules"], queryFn: TradeMatchAPI.rules });
  const [form, setForm] = useState<TradeMatchRules | null>(null);
  useEffect(() => {
    if (data) setForm(data);
  }, [data]);

  const save = useMutation({
    mutationFn: (body: TradeMatchRules) => TradeMatchAPI.saveRules(body),
    onSuccess: (r) => {
      setForm(r);
      qc.setQueryData(["trade-matches", "rules"], r);
      toast.success("Rules saved");
    },
    onError: (e: any) => toast.error(e?.message || "Could not save"),
  });

  if (!form) return null;
  const dirty = JSON.stringify(form) !== JSON.stringify(data);
  const box = "flex items-center gap-2 text-sm";

  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex items-center gap-2 text-base">
          <Settings2 className="size-4 text-primary" /> Rules
        </CardTitle>
        <CardDescription>
          Two trades by different clients match when they are on the exact same contract (same
          symbol, strike and expiry), within the time window of each other (before or after), and
          their quantities are within the tolerance of the larger one. Demo accounts and system
          closes (stop-outs, end-of-day square-offs, expiry settlement, orders an admin placed for a
          client) are left out. Changes apply to trades checked from now on.
        </CardDescription>
      </CardHeader>
      <CardContent className="flex flex-wrap items-end gap-4">
        <label className={box}>
          <input
            type="checkbox"
            checked={form.enabled}
            onChange={(e) => setForm({ ...form, enabled: e.target.checked })}
          />
          Detector on
        </label>
        <label className="flex flex-col gap-1">
          <span className="text-[10px] uppercase tracking-wider text-muted-foreground">Window (± seconds)</span>
          <Input
            type="number"
            min={1}
            max={600}
            value={form.window_sec}
            onChange={(e) => setForm({ ...form, window_sec: Number(e.target.value) })}
            className="h-9 w-[120px]"
          />
        </label>
        <label className="flex flex-col gap-1">
          <span className="text-[10px] uppercase tracking-wider text-muted-foreground">Quantity tolerance (%)</span>
          <Input
            type="number"
            min={0}
            max={100}
            step={1}
            value={form.qty_tolerance_pct}
            onChange={(e) => setForm({ ...form, qty_tolerance_pct: Number(e.target.value) })}
            className="h-9 w-[120px]"
          />
        </label>
        <label className={box}>
          <input
            type="checkbox"
            checked={form.opposite_side}
            onChange={(e) => setForm({ ...form, opposite_side: e.target.checked })}
          />
          Opposite sides <span className="text-[11px] text-muted-foreground">(HIGH)</span>
        </label>
        <label className={box}>
          <input
            type="checkbox"
            checked={form.same_side}
            onChange={(e) => setForm({ ...form, same_side: e.target.checked })}
          />
          Same side <span className="text-[11px] text-muted-foreground">(MEDIUM)</span>
        </label>
        <Button size="sm" disabled={!dirty || save.isPending} loading={save.isPending} onClick={() => save.mutate(form)}>
          Save rules
        </Button>
      </CardContent>
    </Card>
  );
}

/**
 * Trade Matches — different clients trading the same contract at about the
 * same time and size, for the super admin to review. Report-only: nothing here
 * blocks or changes an account.
 *
 * Added at the client's request (Dec 2026).
 */
export default function TradeMatchesPage() {
  const [from, setFrom] = useState(today());
  const [to, setTo] = useState(today());
  const [tab, setTab] = useState<Tab>("NEW");
  const [q, setQ] = useState("");
  const [qDebounced, setQDebounced] = useState("");
  const [exporting, setExporting] = useState(false);
  const markSeen = useMarkTradeMatchesSeen();

  useEffect(() => {
    const t = setTimeout(() => setQDebounced(q.trim()), 350);
    return () => clearTimeout(t);
  }, [q]);

  const filter = {
    date_from: from,
    date_to: to,
    q: qDebounced || undefined,
    ...tabFilter(tab),
  };

  const { data, isLoading, isFetching } = useQuery({
    queryKey: ["trade-matches", "list", from, to, tab, qDebounced],
    queryFn: () => TradeMatchAPI.list({ ...filter, limit: 200 }),
    refetchInterval: 30_000,
  });

  // Opening the page (and every refresh while it is open) counts as having
  // seen the alerts, so the menu badge clears.
  useEffect(() => {
    markSeen();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [data]);

  async function exportExcel() {
    setExporting(true);
    try {
      const blob = await TradeMatchAPI.exportExcel(filter);
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `trade-matches_${from}_to_${to}.xlsx`;
      a.click();
      URL.revokeObjectURL(url);
    } catch (e: any) {
      toast.error(e?.message || "Export failed");
    } finally {
      setExporting(false);
    }
  }

  const counts = data?.counts;
  const rows = data?.rows ?? [];

  return (
    <div className="space-y-4">
      <PageHeader
        title="Trade Matches"
        description="Different clients trading the same contract at about the same time and size. Checked continuously; each alert appears about a minute after the trades, once the window after them has passed. Report-only: no account is blocked or changed from here."
      />

      <RulesCard />

      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-2 text-base">
            <Users2 className="size-4 text-primary" /> Alerts
          </CardTitle>
          <CardDescription>
            <b>High</b> — clients on opposite sides (one bought while another sold): one account&apos;s
            loss can be another&apos;s gain. <b>Medium</b> — all on the same side (copy / mirror
            trading). Three or more clients caught together show as one alert.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-3">
          <div className="flex flex-wrap items-end gap-2">
            <label className="flex flex-col gap-1">
              <span className="text-[10px] uppercase tracking-wider text-muted-foreground">From</span>
              <Input
                type="date"
                max={today()}
                value={from}
                onChange={(e) => setFrom(e.target.value)}
                className="h-9 w-[160px]"
              />
            </label>
            <label className="flex flex-col gap-1">
              <span className="text-[10px] uppercase tracking-wider text-muted-foreground">To</span>
              <Input
                type="date"
                min={from}
                max={today()}
                value={to}
                onChange={(e) => setTo(e.target.value)}
                className="h-9 w-[160px]"
              />
            </label>
            <label className="relative min-w-[200px] flex-1">
              <Search className="pointer-events-none absolute left-2.5 top-1/2 size-3.5 -translate-y-1/2 text-muted-foreground" />
              <Input
                value={q}
                onChange={(e) => setQ(e.target.value)}
                placeholder="Symbol, client code / name or broker"
                className="h-9 pl-8"
              />
            </label>
            {isFetching && <Loader2 className="mb-2.5 size-4 animate-spin text-muted-foreground" />}
            <Button variant="outline" size="sm" className="h-9" onClick={exportExcel} disabled={exporting}>
              {exporting ? <Loader2 className="animate-spin" /> : <Download />} Excel
            </Button>
          </div>

          <div className="flex flex-wrap gap-1.5">
            {TABS.map((t) => {
              const n = counts?.[t.key];
              return (
                <button
                  key={t.key}
                  onClick={() => setTab(t.key)}
                  className={cn(
                    "rounded-md border px-3 py-1.5 text-xs font-medium transition-colors",
                    tab === t.key
                      ? "border-primary bg-primary/10 text-primary"
                      : "border-border text-muted-foreground hover:bg-accent",
                  )}
                >
                  {t.label}
                  {n != null && (
                    <span
                      className={cn(
                        "ml-1.5 font-tabular",
                        (t.key === "HIGH" || t.key === "NEW") && n > 0 && "font-bold text-destructive",
                      )}
                    >
                      {n}
                    </span>
                  )}
                </button>
              );
            })}
          </div>

          {isLoading ? (
            <p className="flex items-center gap-1.5 py-6 text-sm text-muted-foreground">
              <Loader2 className="size-4 animate-spin" /> Loading…
            </p>
          ) : rows.length === 0 ? (
            <p className="py-6 text-center text-sm text-muted-foreground">No trade matches in this range.</p>
          ) : (
            <div className="space-y-2">
              {rows.map((r) => (
                <AlertCard key={r.id} r={r} />
              ))}
              {data && data.total > rows.length && (
                <p className="text-center text-xs text-muted-foreground">
                  Showing the newest {rows.length} of {data.total}. Narrow the dates or export to Excel for all.
                </p>
              )}
            </div>
          )}
        </CardContent>
      </Card>
    </div>
  );
}
