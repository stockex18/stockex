"use client";

import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { Pencil, Plus, Trash2 } from "lucide-react";
import { SettingsAPI } from "@/lib/api";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle, DialogTrigger } from "@/components/ui/dialog";
import { PageHeader } from "@/components/common/PageHeader";
import { DataTable, type Column } from "@/components/common/DataTable";
import { HolidayCoverageBanner } from "@/components/admin/HolidayCoverageBanner";

export default function HolidaysPage() {
  const qc = useQueryClient();
  const [year, setYear] = useState<number | undefined>(new Date().getFullYear());
  const { data, isFetching } = useQuery({
    queryKey: ["admin", "holidays", year],
    queryFn: () => SettingsAPI.holidays(year),
  });

  const [adding, setAdding] = useState(false);
  const blank = { holiday_date: "", description: "", exchange: "NSE", is_muhurat: false, open_time: "", close_time: "" };
  const [form, setForm] = useState(blank);
  // The row being edited. Sent with the save so a changed date or exchange
  // moves THAT holiday instead of adding a second one.
  const [editingId, setEditingId] = useState<string | null>(null);

  function edit(r: any) {
    setEditingId(r.id);
    setForm({
      holiday_date: r.holiday_date,
      description: r.description || "",
      exchange: r.exchange,
      is_muhurat: !!r.is_muhurat,
      open_time: r.open_time || "",
      close_time: r.close_time || "",
    });
    setAdding(true);
  }

  async function add() {
    if (form.is_muhurat && (!form.open_time || !form.close_time)) {
      toast.error("Set the session's start and end time");
      return;
    }
    try {
      // Editing sends the row's id; adding a date + exchange that is already
      // on the calendar edits that day.
      await SettingsAPI.createHoliday({
        ...form,
        is_full_day: !form.is_muhurat,
        ...(editingId ? { id: editingId } : {}),
      });
      toast.success("Saved");
      setAdding(false);
      setEditingId(null);
      setForm(blank);
      qc.invalidateQueries({ queryKey: ["admin", "holidays"] });
    } catch (e: any) {
      toast.error(e.message);
    }
  }

  function addSession(r: any) {
    // A built-in NSE holiday can only be opened by a special session that day.
    setEditingId(null);
    setForm({ ...blank, holiday_date: r.holiday_date, exchange: "NSE", is_muhurat: true, description: "Special session" });
    setAdding(true);
  }

  async function remove(id: string) {
    if (!confirm("Delete this holiday?")) return;
    try {
      await SettingsAPI.deleteHoliday(id);
      toast.success("Deleted");
      qc.invalidateQueries({ queryKey: ["admin", "holidays"] });
    } catch (e: any) {
      toast.error(e.message);
    }
  }

  const cols: Column<any>[] = [
    { key: "holiday_date", header: "Date" },
    { key: "exchange", header: "Exchange" },
    {
      key: "description",
      header: "Description",
      render: (r) =>
        r.built_in ? (
          <span>
            {String(r.description || "").replace(/ \(built-in\)$/, "")}{" "}
            <span
              className="ml-1 rounded bg-muted px-1.5 py-0.5 text-[10px] font-bold uppercase text-muted-foreground"
              title="NSE is closed on this date every year, so it applies even if not added. Add a special session to open the market that day."
            >
              Built-in
            </span>
          </span>
        ) : (
          r.description
        ),
    },
    {
      key: "session",
      header: "Trading",
      render: (r) =>
        r.is_muhurat && r.open_time && r.close_time ? (
          <span className="font-semibold text-emerald-500">
            Muhurat · {r.open_time} – {r.close_time} IST
          </span>
        ) : r.is_full_day ? (
          <span className="text-muted-foreground">Closed all day</span>
        ) : (
          "—"
        ),
    },
    {
      key: "actions",
      header: "",
      align: "right",
      render: (r) =>
        r.built_in ? (
          <div className="flex justify-end">
            <Button variant="ghost" size="sm" onClick={() => addSession(r)}>
              Add session
            </Button>
          </div>
        ) : (
          <div className="flex justify-end gap-1">
            <Button variant="ghost" size="icon" onClick={() => edit(r)} aria-label="Edit">
              <Pencil className="size-4" />
            </Button>
            <Button variant="ghost" size="icon" onClick={() => remove(r.id)} aria-label="Delete">
              <Trash2 className="size-4 text-destructive" />
            </Button>
          </div>
        ),
    },
  ];

  return (
    <div className="space-y-4">
      <PageHeader
        title="Trading holidays"
        actions={
          <div className="flex gap-2">
            <Input
              type="number"
              value={year ?? ""}
              onChange={(e) => setYear(e.target.value ? Number(e.target.value) : undefined)}
              className="h-10 w-24"
              placeholder="Year"
            />
            <Dialog
              open={adding}
              onOpenChange={(o) => {
                setAdding(o);
                if (!o) {
                  setForm(blank);
                  setEditingId(null);
                }
              }}
            >
              <DialogTrigger asChild>
                <Button onClick={() => setEditingId(null)}>
                  <Plus className="size-4" /> Add holiday
                </Button>
              </DialogTrigger>
              <DialogContent>
                <DialogHeader>
                  <DialogTitle>{editingId ? "Edit holiday" : "Holiday / Muhurat session"}</DialogTitle>
                </DialogHeader>
                <div className="space-y-3">
                  <div className="space-y-1.5">
                    <Label>Date</Label>
                    <Input type="date" value={form.holiday_date} onChange={(e) => setForm((f) => ({ ...f, holiday_date: e.target.value }))} />
                  </div>
                  <div className="space-y-1.5">
                    <Label>Exchange</Label>
                    <select
                      value={form.exchange}
                      onChange={(e) => setForm((f) => ({ ...f, exchange: e.target.value }))}
                      className="h-10 w-full rounded-md border border-border bg-background px-3 text-sm"
                    >
                      <option value="NSE">NSE</option>
                      <option value="BSE">BSE</option>
                      <option value="MCX">MCX</option>
                    </select>
                  </div>
                  <div className="space-y-1.5">
                    <Label>Description</Label>
                    <Input value={form.description} onChange={(e) => setForm((f) => ({ ...f, description: e.target.value }))} />
                  </div>
                  <div className="space-y-1.5">
                    <Label>Type</Label>
                    <select
                      value={form.is_muhurat ? "MUHURAT" : "HOLIDAY"}
                      onChange={(e) => setForm((f) => ({ ...f, is_muhurat: e.target.value === "MUHURAT" }))}
                      className="h-10 w-full rounded-md border border-border bg-background px-3 text-sm"
                    >
                      <option value="HOLIDAY">Holiday: market closed all day</option>
                      <option value="MUHURAT">Muhurat / special session: open only between two times</option>
                    </select>
                  </div>
                  {form.is_muhurat && (
                    <div className="space-y-2 rounded-md border border-emerald-500/30 bg-emerald-500/5 p-3">
                      <div className="grid grid-cols-2 gap-2">
                        <div className="space-y-1.5">
                          <Label>From (IST)</Label>
                          <Input
                            type="time"
                            value={form.open_time}
                            onChange={(e) => setForm((f) => ({ ...f, open_time: e.target.value }))}
                          />
                        </div>
                        <div className="space-y-1.5">
                          <Label>To (IST)</Label>
                          <Input
                            type="time"
                            value={form.close_time}
                            onChange={(e) => setForm((f) => ({ ...f, close_time: e.target.value }))}
                          />
                        </div>
                      </div>
                      <p className="text-[11px] text-muted-foreground">
                        That day {form.exchange === "MCX" ? "MCX" : "NSE, BSE and F&O"} trade only in this window,
                        even on a Saturday or Sunday: new orders, exits, pending limit / SL orders and SL / TP /
                        stop-out. Intraday carry runs after it closes.
                        {form.exchange !== "MCX" && " Add a separate MCX row if MCX also has a session."}
                      </p>
                    </div>
                  )}
                </div>
                <DialogFooter>
                  <Button variant="outline" onClick={() => setAdding(false)}>
                    Cancel
                  </Button>
                  <Button onClick={add}>Save</Button>
                </DialogFooter>
              </DialogContent>
            </Dialog>
          </div>
        }
      />
      <HolidayCoverageBanner showLink={false} />
      <p className="text-xs text-muted-foreground">
        On a full-day holiday nothing trades for that exchange: new orders, exits, pending limit / SL orders, SL / TP /
        stop-outs, the intraday carry sweep and expiry settlement all wait. A holiday that is not on this calendar runs as
        a normal trading day. NSE&apos;s fixed-date holidays (26 Jan, 1 May, 15 Aug, 2 Oct, 25 Dec) are built in;
        add every other NSE and MCX holiday from the exchanges&apos; yearly lists.
      </p>
      <DataTable columns={cols} rows={data} keyExtractor={(r) => r.id} loading={isFetching && !data} />
    </div>
  );
}
