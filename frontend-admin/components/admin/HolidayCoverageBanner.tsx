"use client";

import Link from "next/link";
import { useQuery } from "@tanstack/react-query";
import { CalendarX } from "lucide-react";
import { SettingsAPI } from "@/lib/api";
import { isSuperAdmin } from "@/lib/permissions";
import { useAdminAuthStore } from "@/stores/authStore";

/**
 * Warns the super admin when the holiday calendar has no full-day holiday for
 * NSE or MCX in the coming months. A holiday missing from the calendar runs as
 * a trading day — on 25 Dec 2026 "Square off all" filled NSE futures at the
 * previous day's frozen price. NSE's fixed-date holidays (26 Jan, 1 May,
 * 15 Aug, 2 Oct, 25 Dec) are built in; everything else must be entered.
 */
export function HolidayCoverageBanner({ showLink = true }: { showLink?: boolean }) {
  const admin = useAdminAuthStore((s) => s.admin);
  const superAdmin = isSuperAdmin(admin);
  const { data } = useQuery({
    queryKey: ["admin", "holidays", "coverage"],
    queryFn: SettingsAPI.holidayCoverage,
    enabled: superAdmin,
    staleTime: 10 * 60_000,
  });
  if (!superAdmin || !data?.warn) return null;
  const missing = (["NSE", "MCX"] as const).filter((ex) => !data.exchanges[ex]?.upcoming);
  return (
    <div className="flex flex-wrap items-center gap-2 rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-sm text-amber-700 dark:text-amber-300">
      <CalendarX className="size-4 shrink-0" />
      <span>
        <b>Holiday calendar is empty for {missing.join(" and ")}</b> for the next {data.window_days} days. A holiday
        that is not on the calendar runs as a normal trading day (orders, square-off and stop-outs at the previous
        day&apos;s price). Add the exchange&apos;s holidays.
        {missing.includes("NSE") && " NSE's fixed-date holidays (26 Jan, 1 May, 15 Aug, 2 Oct, 25 Dec) already apply."}
      </span>
      {showLink && (
        <Link href="/holidays" className="ml-auto font-semibold underline underline-offset-2">
          Open holiday calendar
        </Link>
      )}
    </div>
  );
}
