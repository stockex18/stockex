"use client";

import { useEffect, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { useTheme } from "next-themes";
import {
  AtSign,
  Bell,
  BellOff,
  Building2,
  CalendarClock,
  Check,
  ChevronDown,
  ChevronRight,
  Coins,
  Loader2,
  Mail,
  MapPin,
  Moon,
  Palette,
  Phone,
  Play,
  Search,
  ShieldCheck,
  Sun,
  User,
  UserX,
  Volume2,
  VolumeX,
} from "lucide-react";
import { toast } from "sonner";
import { useAdminAuthStore } from "@/stores/authStore";
import { SettingsAPI, AdminMeAPI, ManagementAPI, type SignupSearchBroker } from "@/lib/api";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { PortfolioCapCard } from "@/components/admin/PortfolioCapCard";
import { PageHeader } from "@/components/common/PageHeader";
import { MY_PROFILE_KEY } from "@/components/common/BrokerAreaBanner";
import { EditContactDialog } from "@/components/common/EditContactDialog";
import { cn } from "@/lib/utils";
import { playNotifyPing } from "@/lib/notify-sound";

/**
 * Slimmed-down Platform Settings — operator request was to drop every
 * auto-generated platform.* knob and surface only the three controls
 * an admin actually touches day-to-day:
 *
 *   1. Theme        — light / dark / system, via next-themes
 *   2. Profile      — read-only identity card (name / email / mobile /
 *                     role) pulled from the auth store
 *   3. Notifications — master on/off for the WhatsApp-style live
 *                     toast + ping (deposit / withdrawal request
 *                     events from AdminWsBridge). Persisted in
 *                     localStorage under NOTIFY_KEY so the WsBridge
 *                     can read it without re-mounting.
 *
 * Everything else (platform.name, support_email, currency, …) was
 * noise on a mobile screen and was driving operators away from this
 * page. If those knobs ever need a UI again, give them their own
 * /settings/branding-style page.
 */

const NOTIFY_KEY = "admin.notifications.enabled";

/** Read the persisted notification toggle. Default: ON. Kept local to
 *  the page (not exported) — Next.js App Router only allows the
 *  default page export from a `page.tsx` file. AdminWsBridge defines
 *  its own copy of this helper since it runs even when the settings
 *  page isn't mounted. */
function readNotifyEnabled(): boolean {
  if (typeof window === "undefined") return true;
  const v = window.localStorage.getItem(NOTIFY_KEY);
  return v === null ? true : v === "1";
}

export default function PlatformSettingsPage() {
  return (
    <div className="space-y-4">
      <PageHeader
        title="Platform settings"
        description="Theme, your profile, and live notification preferences."
      />

      <div className="grid grid-cols-1 gap-4 lg:grid-cols-3">
        <ThemeCard />
        <ProfileCard />
        <NotificationsCard />
        <OtpSwitchCard />
        <WeeklySettlementCard />
        <PlatformChargeCard />
        <ZeroBalanceAutocloseCard />
        <PortfolioCapCard />
      </div>

      <BrokerSearchVisibilityCard
        field="hidden_admin_ids"
        title="Signup broker search"
        description={
          <>
            Which admins&apos; brokers appear when a <span className="font-medium text-foreground">user</span>{" "}
            searches at signup. Turn an admin <span className="font-medium text-foreground">OFF</span> to hide
            all their brokers, or open an admin with the arrow to show or hide single brokers.
          </>
        }
      />

      <BrokerSearchVisibilityCard
        field="hidden_signup_admin_ids"
        title="Broker signup — choose your admin"
        description={
          <>
            Which admins a <span className="font-medium text-foreground">new broker</span> can pick at
            registration. Turn an admin <span className="font-medium text-foreground">OFF</span> and no broker
            can sign up under them. Separate from the list above.
          </>
        }
      />

      <BrokerSearchVisibilityCard
        field="hidden_user_signup_admin_ids"
        title="User signup — choose your admin"
        description={
          <>
            Shows a <span className="font-medium text-foreground">Choose your admin</span> field on the{" "}
            <span className="font-medium text-foreground">user</span> registration form. The user picks an admin, then
            one of that admin&apos;s brokers. Switch the field <span className="font-medium text-foreground">OFF</span>{" "}
            and it is not shown at all. Turn an admin OFF to leave them out of the field.
          </>
        }
      />
    </div>
  );
}

/* ── Signup visibility (SUPER_ADMIN) ──────────────────────────────────
   Three lists, same shape, one card: whose BROKERS a user sees at signup,
   which ADMINS a brand-new broker may sign up under, and which ADMINS a user
   may pick at signup. Kept apart deliberately — an admin can be right for one
   and wrong for another. The user-signup card also carries the field's own
   on/off switch. */
function BrokerSearchVisibilityCard({
  field,
  title,
  description,
}: {
  field: "hidden_admin_ids" | "hidden_signup_admin_ids" | "hidden_user_signup_admin_ids";
  title: string;
  description: React.ReactNode;
}) {
  const admin = useAdminAuthStore((s) => s.admin);
  const isSuperAdmin = (admin?.role ?? "") === "SUPER_ADMIN";
  const [admins, setAdmins] = useState<any[]>([]);
  const [hidden, setHidden] = useState<Set<string>>(new Set());
  const [loading, setLoading] = useState(true);
  const [q, setQ] = useState("");
  // Only the user-signup card has a master switch: the field itself on/off.
  const hasSwitch = field === "hidden_user_signup_admin_ids";
  const [fieldOn, setFieldOn] = useState(false);
  const [savingSwitch, setSavingSwitch] = useState(false);
  // Only the broker-search card lists each admin's brokers, with a switch
  // per broker (client request 22 Dec 2026). The other two cards pick ADMINS.
  const showBrokers = field === "hidden_admin_ids";
  const [hiddenBrokers, setHiddenBrokers] = useState<Set<string>>(new Set());
  const [expanded, setExpanded] = useState<Set<string>>(new Set());
  const [brokersByAdmin, setBrokersByAdmin] = useState<
    Record<string, SignupSearchBroker[] | "loading" | "error">
  >({});

  useEffect(() => {
    if (!isSuperAdmin) return;
    (async () => {
      try {
        const [list, h] = await Promise.all([
          ManagementAPI.listSubAdmins({ page_size: 200 }),
          SettingsAPI.brokerSearchHidden(),
        ]);
        setAdmins((list as any)?.items ?? (Array.isArray(list) ? list : []));
        setHidden(new Set((h as any)?.[field] ?? []));
        setHiddenBrokers(new Set(h?.hidden_broker_ids ?? []));
        setFieldOn(!!h?.user_signup_admin_picker);
      } catch {
        /* ignore */
      } finally {
        setLoading(false);
      }
    })();
  }, [isSuperAdmin, field]);

  if (!isSuperAdmin) return null;

  async function toggle(id: string) {
    const prev = hidden;
    const next = new Set(prev);
    next.has(id) ? next.delete(id) : next.add(id);
    setHidden(next);
    try {
      await SettingsAPI.setBrokerSearchHidden({ [field]: [...next] });
    } catch (e: any) {
      toast.error(e?.message || "Save failed");
      setHidden(prev); // revert
    }
  }

  async function loadBrokers(adminId: string) {
    setBrokersByAdmin((m) => ({ ...m, [adminId]: "loading" }));
    try {
      const rows = await SettingsAPI.brokerSearchBrokers(adminId);
      setBrokersByAdmin((m) => ({ ...m, [adminId]: Array.isArray(rows) ? rows : [] }));
    } catch {
      setBrokersByAdmin((m) => ({ ...m, [adminId]: "error" }));
    }
  }

  function toggleExpand(adminId: string) {
    const next = new Set(expanded);
    if (next.has(adminId)) {
      next.delete(adminId);
    } else {
      next.add(adminId);
      const cur = brokersByAdmin[adminId];
      if (cur === undefined || cur === "error") void loadBrokers(adminId);
    }
    setExpanded(next);
  }

  async function toggleBroker(id: string) {
    const prev = hiddenBrokers;
    const next = new Set(prev);
    next.has(id) ? next.delete(id) : next.add(id);
    setHiddenBrokers(next);
    try {
      await SettingsAPI.setBrokerSearchHidden({ hidden_broker_ids: [...next] });
    } catch (e: any) {
      toast.error(e?.message || "Save failed");
      setHiddenBrokers(prev); // revert
    }
  }

  async function toggleField() {
    const next = !fieldOn;
    setFieldOn(next);
    setSavingSwitch(true);
    try {
      await SettingsAPI.setBrokerSearchHidden({ user_signup_admin_picker: next });
      toast.success(next ? "Admin field is now shown at user signup" : "Admin field is now hidden at user signup");
    } catch (e: any) {
      toast.error(e?.message || "Save failed");
      setFieldOn(!next); // revert
    } finally {
      setSavingSwitch(false);
    }
  }

  const needle = q.trim().toLowerCase();
  const filtered = admins.filter(
    (a) =>
      !needle ||
      String(a.full_name || "").toLowerCase().includes(needle) ||
      String(a.user_code || "").toLowerCase().includes(needle),
  );

  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex items-center gap-2 text-base">
          <Building2 className="size-4 text-primary" /> {title}
        </CardTitle>
        <CardDescription>{description}</CardDescription>
      </CardHeader>
      <CardContent className="space-y-3">
        {hasSwitch && (
          <div
            className={cn(
              "flex items-center justify-between gap-3 rounded-lg border p-3",
              fieldOn ? "border-emerald-500/50 bg-emerald-500/5" : "border-border/60 bg-muted/30",
            )}
          >
            <span className="min-w-0">
              <span className="block text-sm font-semibold">Show admin field at user signup</span>
              <span className="block text-[11px] text-muted-foreground">
                {fieldOn
                  ? "Users must pick an admin, then one of that admin's brokers."
                  : "Hidden — users pick a broker only, as before."}
              </span>
            </span>
            <span className="flex shrink-0 items-center gap-2">
              <span className={cn("text-[10px] font-bold uppercase", fieldOn ? "text-emerald-600 dark:text-emerald-400" : "text-muted-foreground")}>
                {fieldOn ? "On" : "Off"}
              </span>
              <button
                type="button"
                onClick={toggleField}
                disabled={loading || savingSwitch}
                aria-pressed={fieldOn}
                aria-label={fieldOn ? "Hide the admin field at user signup" : "Show the admin field at user signup"}
                className={cn(
                  "relative inline-flex h-7 w-12 shrink-0 cursor-pointer items-center rounded-full transition-colors disabled:cursor-not-allowed disabled:opacity-60",
                  fieldOn ? "bg-emerald-500" : "bg-muted",
                )}
              >
                <span className={cn("inline-block size-5 transform rounded-full bg-white shadow transition-transform", fieldOn ? "translate-x-6" : "translate-x-1")} />
              </button>
            </span>
          </div>
        )}
        <div className="relative">
          <Search className="pointer-events-none absolute left-2.5 top-1/2 size-4 -translate-y-1/2 text-muted-foreground" />
          <Input value={q} onChange={(e) => setQ(e.target.value)} placeholder="Search admins" className="h-9 pl-8" />
        </div>
        {loading ? (
          <div className="py-6 text-center text-sm text-muted-foreground">Loading admins…</div>
        ) : filtered.length === 0 ? (
          <div className="py-6 text-center text-sm text-muted-foreground">No admins found.</div>
        ) : (
          <div className="space-y-1.5">
            {filtered.map((a) => {
              const shown = !hidden.has(a.id);
              const isOpen = showBrokers && expanded.has(a.id);
              const brokers = brokersByAdmin[a.id];
              return (
                <div key={a.id} className="rounded-lg border border-border/60 bg-card">
                <div className="flex items-center justify-between gap-2 p-2.5">
                  <span className="flex min-w-0 items-center gap-1.5">
                    {showBrokers && (
                      <button
                        type="button"
                        onClick={() => toggleExpand(a.id)}
                        aria-expanded={isOpen}
                        aria-label={isOpen ? "Hide this admin's brokers list" : "Show this admin's brokers list"}
                        className="flex size-6 shrink-0 items-center justify-center rounded text-muted-foreground hover:bg-muted hover:text-foreground"
                      >
                        {isOpen ? <ChevronDown className="size-4" /> : <ChevronRight className="size-4" />}
                      </button>
                    )}
                    <span className="min-w-0">
                      <span className="block truncate text-sm font-semibold">{a.full_name || a.user_code}</span>
                      <span className="block font-mono text-[11px] text-muted-foreground">
                        {a.user_code}
                        {typeof a.broker_count === "number" ? ` · ${a.broker_count} broker${a.broker_count === 1 ? "" : "s"}` : ""}
                      </span>
                    </span>
                  </span>
                  <span className="flex shrink-0 items-center gap-2">
                    <span className={cn("text-[10px] font-bold uppercase", shown ? "text-emerald-600 dark:text-emerald-400" : "text-muted-foreground")}>
                      {shown ? "Shown" : "Hidden"}
                    </span>
                    <button
                      type="button"
                      onClick={() => toggle(a.id)}
                      aria-pressed={shown}
                      aria-label={
                        field === "hidden_admin_ids"
                          ? shown
                            ? "Hide this admin's brokers"
                            : "Show this admin's brokers"
                          : field === "hidden_user_signup_admin_ids"
                            ? shown
                              ? "Hide this admin from user signup"
                              : "Show this admin in user signup"
                            : shown
                              ? "Hide this admin from broker signup"
                              : "Show this admin in broker signup"
                      }
                      className={cn(
                        "relative inline-flex h-7 w-12 shrink-0 cursor-pointer items-center rounded-full transition-colors",
                        shown ? "bg-emerald-500" : "bg-muted",
                      )}
                    >
                      <span className={cn("inline-block size-5 transform rounded-full bg-white shadow transition-transform", shown ? "translate-x-6" : "translate-x-1")} />
                    </button>
                  </span>
                </div>
                {isOpen && (
                  <div className="space-y-1 border-t border-border/60 py-2 pl-9 pr-2.5">
                    {brokers === undefined || brokers === "loading" ? (
                      <div className="py-2 text-xs text-muted-foreground">Loading brokers…</div>
                    ) : brokers === "error" ? (
                      <div className="flex items-center gap-2 py-2 text-xs text-muted-foreground">
                        Could not load brokers.
                        <button type="button" onClick={() => loadBrokers(a.id)} className="font-medium text-primary hover:underline">
                          Retry
                        </button>
                      </div>
                    ) : brokers.length === 0 ? (
                      <div className="py-2 text-xs text-muted-foreground">No active brokers under this admin.</div>
                    ) : (
                      brokers.map((b) => {
                        // The admin's switch wins: with the admin OFF, every
                        // broker under them is hidden whatever their own switch says.
                        const brokerOn = !hiddenBrokers.has(b.id);
                        const brokerShown = shown && brokerOn;
                        return (
                          <div key={b.id} className="flex items-center justify-between gap-2 rounded-md bg-muted/30 px-2.5 py-2">
                            <span className="min-w-0">
                              <span className="block truncate text-[13px] font-medium">
                                {b.brand_name || b.full_name || b.user_code}
                                {b.brand_name && b.full_name ? (
                                  <span className="font-normal text-muted-foreground"> · {b.full_name}</span>
                                ) : null}
                              </span>
                              <span className="block truncate font-mono text-[11px] text-muted-foreground">
                                {b.user_code}
                                {b.city ? ` · ${b.city}` : ""}
                                {b.parent_name ? ` · under ${b.parent_name}` : ""}
                              </span>
                            </span>
                            <span className="flex shrink-0 items-center gap-2">
                              <span
                                className={cn(
                                  "text-[10px] font-bold uppercase",
                                  brokerShown ? "text-emerald-600 dark:text-emerald-400" : "text-muted-foreground",
                                )}
                              >
                                {brokerShown ? "Shown" : !shown ? "Admin off" : "Hidden"}
                              </span>
                              <button
                                type="button"
                                onClick={() => toggleBroker(b.id)}
                                disabled={!shown}
                                aria-pressed={brokerOn}
                                aria-label={brokerOn ? "Hide this broker from user signup search" : "Show this broker in user signup search"}
                                title={!shown ? "Turn the admin on first" : undefined}
                                className={cn(
                                  "relative inline-flex h-6 w-10 shrink-0 cursor-pointer items-center rounded-full transition-colors disabled:cursor-not-allowed disabled:opacity-50",
                                  brokerShown ? "bg-emerald-500" : "bg-muted",
                                )}
                              >
                                <span
                                  className={cn(
                                    "inline-block size-4 transform rounded-full bg-white shadow transition-transform",
                                    brokerShown ? "translate-x-5" : "translate-x-1",
                                  )}
                                />
                              </button>
                            </span>
                          </div>
                        );
                      })
                    )}
                  </div>
                )}
                </div>
              );
            })}
          </div>
        )}
      </CardContent>
    </Card>
  );
}


// ── Theme ────────────────────────────────────────────────────────────

function ThemeCard() {
  const { resolvedTheme, setTheme, theme: setting } = useTheme();
  const [mounted, setMounted] = useState(false);
  useEffect(() => setMounted(true), []);

  const current: "light" | "dark" | "system" = mounted
    ? (setting as any) || "system"
    : "system";
  const effective = mounted ? resolvedTheme : "dark";

  const options: { key: "light" | "dark" | "system"; label: string; Icon: typeof Sun }[] = [
    { key: "light",  label: "Light",  Icon: Sun },
    { key: "dark",   label: "Dark",   Icon: Moon },
    { key: "system", label: "System", Icon: Palette },
  ];

  return (
    <Card data-tour="st-theme" className="overflow-hidden">
      <CardHeader>
        <CardTitle className="flex items-center gap-2 text-base">
          <Palette className="size-4 text-primary" /> Theme
        </CardTitle>
        <CardDescription>
          Currently active: <span className="font-semibold capitalize text-foreground">{effective}</span>
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-2">
        {options.map(({ key, label, Icon }) => {
          const active = current === key;
          return (
            <button
              key={key}
              type="button"
              onClick={() => setTheme(key)}
              className={cn(
                "flex w-full items-center gap-3 rounded-md border px-3 py-2.5 text-sm transition-colors",
                active
                  ? "border-primary bg-primary/10 text-foreground"
                  : "border-border bg-card text-muted-foreground hover:border-primary/40 hover:text-foreground",
              )}
            >
              <Icon className={cn("size-4", active && "text-primary")} />
              <span className="flex-1 text-left font-medium">{label}</span>
              {active && <Check className="size-4 text-primary" />}
            </button>
          );
        })}
      </CardContent>
    </Card>
  );
}


// ── Profile ─────────────────────────────────────────────────────────

function ProfileCard() {
  const admin = useAdminAuthStore((s) => s.admin);
  const refreshMe = useAdminAuthStore((s) => s.refreshMe);
  // Own email / mobile (client request, 23 Dec 2026). The signed-in record
  // has no mobile, so both are read from /admin/me/profile.
  const [contact, setContact] = useState<{ email: string | null; mobile: string | null } | null>(null);
  const [contactOpen, setContactOpen] = useState(false);
  useEffect(() => {
    if (!admin) return;
    AdminMeAPI.profile()
      .then((p: any) => setContact({ email: p?.email ?? null, mobile: p?.mobile ?? null }))
      .catch(() => setContact({ email: admin.email ?? null, mobile: null }));
  }, [admin]);
  if (!admin) {
    return (
      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-2 text-base">
            <User className="size-4 text-primary" /> Profile
          </CardTitle>
        </CardHeader>
        <CardContent>
          <p className="text-sm text-muted-foreground">Not signed in.</p>
        </CardContent>
      </Card>
    );
  }

  const initials = (admin.full_name || admin.user_code || "?")
    .split(/\s+/)
    .map((s: string) => s[0])
    .filter(Boolean)
    .slice(0, 2)
    .join("")
    .toUpperCase();

  return (
    <Card data-tour="st-profile" className="overflow-hidden">
      <CardHeader>
        <CardTitle className="flex items-center gap-2 text-base">
          <User className="size-4 text-primary" /> Profile
        </CardTitle>
        <CardDescription>Signed-in admin identity</CardDescription>
      </CardHeader>
      <CardContent className="space-y-3">
        <div className="flex items-center gap-3 rounded-md border border-border bg-card p-3">
          <div className="grid size-12 place-items-center rounded-full bg-primary/15 text-base font-semibold text-primary">
            {initials}
          </div>
          <div className="min-w-0 flex-1">
            <div className="truncate text-sm font-semibold">{admin.full_name || "—"}</div>
            <div className="truncate font-mono text-[11px] text-muted-foreground">
              {admin.user_code || "—"}
            </div>
          </div>
          <span className="rounded-full bg-primary/10 px-2 py-0.5 text-[10px] font-bold uppercase tracking-wider text-primary">
            {admin.role}
          </span>
        </div>

        <ul className="space-y-1.5 text-sm">
          <ProfileRow Icon={Mail} label="Email" value={contact?.email || admin.email || "—"} />
          <ProfileRow Icon={Phone} label="Mobile" value={contact?.mobile || "—"} />
          <ProfileRow
            Icon={ShieldCheck}
            label="Role"
            value={String(admin.role).replace(/_/g, " ")}
          />
        </ul>
        <Button variant="outline" size="sm" onClick={() => setContactOpen(true)} disabled={!contact}>
          <AtSign className="size-4" /> Edit email / mobile
        </Button>
        <EditContactDialog
          open={contactOpen}
          onOpenChange={setContactOpen}
          title="Edit your email / mobile"
          email={contact?.email ?? admin.email}
          mobile={contact?.mobile}
          onSave={async (body) => {
            const res: any = await AdminMeAPI.setProfile(body);
            setContact({ email: res?.email ?? null, mobile: res?.mobile ?? null });
          }}
          onSaved={() => void refreshMe()}
        />

        <CityEditor />
      </CardContent>
    </Card>
  );
}

/* Self-service place — a BROKER sets this so they show up in the signup
   broker-search. Visible to every admin-tier user.

   City and PIN are saved together because they answer the same question and
   a broker who fills in one and forgets the other is missing from half the
   searches. The client-side picker offers City and PIN code as separate
   modes: a city name is how most people look, a PIN is how someone finds a
   broker in their own locality rather than somewhere else in a big city. */
function CityEditor() {
  const queryClient = useQueryClient();
  // A broker's city and PIN are required (the client picker searches on
  // them); the server refuses a blank one, so the form says so first.
  const isBroker = String(useAdminAuthStore((s) => s.admin)?.role ?? "").toUpperCase() === "BROKER";
  const [brand, setBrand] = useState("");
  const [city, setCity] = useState("");
  const [pincode, setPincode] = useState("");
  const [gender, setGender] = useState("");
  const [initial, setInitial] = useState({ brand: "", city: "", pincode: "", gender: "" });
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    AdminMeAPI.profile()
      .then((p) => {
        setBrand(p?.brand_name || "");
        setCity(p?.city || "");
        setPincode(p?.pincode || "");
        setGender(p?.gender || "");
        setInitial({ brand: p?.brand_name || "", city: p?.city || "", pincode: p?.pincode || "", gender: p?.gender || "" });
      })
      .catch(() => {});
  }, []);

  const dirty =
    brand.trim() !== initial.brand.trim() ||
    city.trim() !== initial.city.trim() ||
    pincode.trim() !== initial.pincode.trim() ||
    gender !== initial.gender;
  // Caught here so the broker is told before the round trip, not after.
  const pinBad = pincode.trim() !== "" && !/^[1-9]\d{5}$/.test(pincode.trim());
  const placeMissing = isBroker && (!city.trim() || !pincode.trim());

  async function save() {
    setSaving(true);
    try {
      const res = await AdminMeAPI.setProfile({ brand_name: brand, city, pincode, gender });
      setInitial({ brand: res?.brand_name || "", city: res?.city || "", pincode: res?.pincode || "", gender: res?.gender || "" });
      setGender(res?.gender || "");
      setBrand(res?.brand_name || "");
      setCity(res?.city || "");
      setPincode(res?.pincode || "");
      // Drops the "add your city / PIN" banner as soon as they are filled.
      void queryClient.invalidateQueries({ queryKey: MY_PROFILE_KEY });
      toast.success("Place saved");
    } catch (e: any) {
      toast.error(e?.message || "Could not save");
    } finally {
      setSaving(false);
    }
  }

  return (
    <div data-tour="st-place" className="rounded-md border border-border bg-card p-3">
      <div className="flex items-center gap-1.5 text-xs font-semibold text-muted-foreground">
        <MapPin className="size-3.5 text-primary" /> Your brand, city and PIN code
      </div>
      <p className="mt-0.5 text-[11px] text-muted-foreground">
        Brokers: set these so clients can find you in the signup broker-search — by the
        brand you trade under, by city, or by PIN code to find brokers in their own area.
        Clients see your brand name, never your own name; leave it blank and they see your
        broker code. Choose Female to be listed under the picker&apos;s &quot;Female brokers&quot;
        tab; otherwise you&apos;re under &quot;Male brokers&quot;.
      </p>
      <div className="mt-2">
        <Input
          value={brand}
          onChange={(e) => setBrand(e.target.value)}
          maxLength={64}
          placeholder="Brand name — what clients see when choosing a broker"
          className="h-9"
        />
      </div>
      <div className="mt-2">
        <select
          value={gender}
          onChange={(e) => setGender(e.target.value)}
          aria-label="Gender"
          className="h-9 w-full rounded-md border border-input bg-background px-3 text-sm sm:w-56"
        >
          <option value="">Gender — prefer not to say</option>
          <option value="FEMALE">Female</option>
          <option value="MALE">Male</option>
          <option value="OTHER">Other</option>
        </select>
      </div>
      <div className="mt-2 flex flex-col gap-2 sm:flex-row sm:items-start">
        <Input
          value={city}
          onChange={(e) => setCity(e.target.value)}
          placeholder={isBroker ? "City (required) — e.g. Mumbai" : "City — e.g. Mumbai"}
          className="h-9"
        />
        <div className="sm:w-40">
          <Input
            value={pincode}
            onChange={(e) => setPincode(e.target.value.replace(/\D/g, "").slice(0, 6))}
            inputMode="numeric"
            placeholder={isBroker ? "PIN (required) — 400001" : "PIN — 400001"}
            className="h-9"
          />
          {pinBad && (
            <p className="mt-1 text-[11px] text-destructive">Enter a valid 6-digit PIN code.</p>
          )}
        </div>
        <Button
          size="sm"
          disabled={saving || !dirty || pinBad || placeMissing}
          loading={saving}
          onClick={save}
          className="sm:shrink-0"
        >
          Save
        </Button>
      </div>
    </div>
  );
}

function ProfileRow({
  Icon,
  label,
  value,
}: {
  Icon: typeof User;
  label: string;
  value: string;
}) {
  return (
    <li className="flex items-center gap-3 rounded-md bg-muted/30 px-3 py-2">
      <Icon className="size-4 shrink-0 text-muted-foreground" />
      <div className="flex-1">
        <div className="text-[10px] uppercase tracking-wider text-muted-foreground">{label}</div>
        <div className="truncate text-sm font-medium">{value}</div>
      </div>
    </li>
  );
}


// ── Notifications ───────────────────────────────────────────────────

function NotificationsCard() {
  const [enabled, setEnabled] = useState<boolean>(() => readNotifyEnabled());
  const [mounted, setMounted] = useState(false);
  useEffect(() => setMounted(true), []);

  function toggle(v: boolean) {
    setEnabled(v);
    if (typeof window !== "undefined") {
      window.localStorage.setItem(NOTIFY_KEY, v ? "1" : "0");
      // Broadcast to any open admin tab/window so they all flip together.
      window.dispatchEvent(new StorageEvent("storage", { key: NOTIFY_KEY, newValue: v ? "1" : "0" }));
    }
  }

  function testPing() {
    if (!enabled) return;
    playNotifyPing();
  }

  return (
    <Card data-tour="st-alerts" className="overflow-hidden">
      <CardHeader>
        <CardTitle className="flex items-center gap-2 text-base">
          {enabled ? (
            <Bell className="size-4 text-emerald-500" />
          ) : (
            <BellOff className="size-4 text-muted-foreground" />
          )}
          Notifications
        </CardTitle>
        <CardDescription>
          Live toast + ping when a user submits a deposit / withdrawal request.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-3">
        {/* Master switch — large pill row that's easy to tap on phones */}
        <div className="flex items-center justify-between rounded-md border border-border bg-card p-3">
          <div className="min-w-0">
            <div className="text-sm font-semibold">Live alerts</div>
            <div className="text-[11px] text-muted-foreground">
              {enabled ? "On — deposits / withdrawals will ping" : "Off — silent mode"}
            </div>
          </div>
          <button
            type="button"
            onClick={() => toggle(!enabled)}
            aria-pressed={enabled}
            aria-label={enabled ? "Turn notifications off" : "Turn notifications on"}
            className={cn(
              "relative inline-flex h-7 w-12 shrink-0 cursor-pointer items-center rounded-full transition-colors",
              enabled ? "bg-emerald-500" : "bg-muted",
            )}
          >
            <span
              className={cn(
                "inline-block size-5 transform rounded-full bg-white shadow transition-transform",
                enabled ? "translate-x-6" : "translate-x-1",
              )}
            />
          </button>
        </div>

        {/* Test button — proves the sound permission is granted and the
            file is reachable. Disabled while notifications are off so
            the operator can't ping themselves through a silenced state. */}
        <Button
          type="button"
          variant="outline"
          className="w-full justify-center gap-2"
          disabled={!mounted || !enabled}
          onClick={testPing}
        >
          {enabled ? <Volume2 className="size-4" /> : <VolumeX className="size-4" />}
          Test sound
        </Button>

        <ul className="space-y-1 text-[11px] text-muted-foreground">
          <li>· Toast pops top-right with the user name + amount.</li>
          <li>· One short ping plays at the same time.</li>
          <li>· Each toast has a "View" button that opens /payments.</li>
          <li>· Setting is saved to this browser only.</li>
        </ul>
      </CardContent>
    </Card>
  );
}


// ── Weekly settlement ───────────────────────────────────────────────

/**
 * Weekly mark-to-market settlement control. Super-admin only.
 *
 *   • Toggle  — flips the `weekly_settlement.enabled` PlatformSetting via
 *               the backend (kill-switch; default ON).
 *   • Run now — manually triggers the batch for the current ISO week so the
 *               operator can verify it end-to-end before the first scheduled
 *               Saturday. Idempotent on the backend (unique per-week batch).
 *
 * The engine itself runs server-side every Saturday 00:00 IST regardless of
 * this page — this card only exposes the on/off switch + a manual trigger.
 */
const WEEKLY_SETTLEMENT_KEY = "weekly_settlement.enabled";

function WeeklySettlementCard() {
  const admin = useAdminAuthStore((s) => s.admin);
  const [enabled, setEnabled] = useState<boolean>(true);
  const [loaded, setLoaded] = useState(false);
  const [toggling, setToggling] = useState(false);
  const [running, setRunning] = useState(false);

  const role = String(admin?.role || "");
  // Card is visible to ADMIN + SUPER_ADMIN only (brokers / sub-brokers excluded).
  const canSee = role === "SUPER_ADMIN" || role === "ADMIN";
  // The platform-wide auto-run kill-switch is super-admin only; admins get
  // the scoped "Run now" for their own user pool.
  const isSuperAdmin = role === "SUPER_ADMIN";

  useEffect(() => {
    if (!isSuperAdmin) return;
    let alive = true;
    SettingsAPI.platformList("trading")
      .then((rows) => {
        if (!alive) return;
        const row = (rows || []).find((r: any) => r?.key === WEEKLY_SETTLEMENT_KEY);
        // Default ON when the row doesn't exist yet (matches backend default).
        setEnabled(row ? Boolean(row.value) : true);
        setLoaded(true);
      })
      .catch(() => {
        if (alive) setLoaded(true);
      });
    return () => {
      alive = false;
    };
  }, [isSuperAdmin]);

  if (!canSee) return null;

  async function toggle(next: boolean) {
    setToggling(true);
    try {
      await SettingsAPI.setWeeklySettlementEnabled(next);
      setEnabled(next);
      toast.success(next ? "Weekly settlement enabled" : "Weekly settlement disabled");
    } catch (e: any) {
      toast.error(e?.message || "Failed to update setting");
    } finally {
      setToggling(false);
    }
  }

  async function runNow() {
    setRunning(true);
    try {
      const res = await SettingsAPI.weeklySettlementRun();
      if ((res as any)?.skipped_reason || (res as any)?.skipped) {
        toast.message("Settlement not run", {
          description: `Reason: ${(res as any)?.reason || (res as any)?.skipped_reason || "disabled / already done"}`,
        });
      } else {
        toast.success(`Settlement ${res.week_key ?? ""} done`, {
          description: `Settled ${res.settled ?? 0} · skipped ${res.skipped ?? 0} · failed ${res.failed ?? 0} (of ${res.total ?? 0})`,
        });
      }
    } catch (e: any) {
      toast.error(e?.message || "Settlement run failed");
    } finally {
      setRunning(false);
    }
  }

  return (
    <Card className="overflow-hidden">
      <CardHeader>
        <CardTitle className="flex items-center gap-2 text-base">
          <CalendarClock className="size-4 text-primary" /> Weekly settlement
        </CardTitle>
        <CardDescription>
          Saturday 00:00 IST: books open-position P&amp;L to wallets and re-opens
          each position at the settlement price.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-3">
        {/* Platform-wide auto-run switch — SUPER_ADMIN only. */}
        {isSuperAdmin ? (
          <div className="flex items-center justify-between rounded-md border border-border bg-card p-3">
            <div className="min-w-0">
              <div className="text-sm font-semibold">Auto-run weekly</div>
              <div className="text-[11px] text-muted-foreground">
                {enabled ? "On — fires every Saturday (all users)" : "Off — engine paused"}
              </div>
            </div>
            <button
              type="button"
              onClick={() => toggle(!enabled)}
              disabled={!loaded || toggling}
              aria-pressed={enabled}
              aria-label={enabled ? "Disable weekly settlement" : "Enable weekly settlement"}
              className={cn(
                "relative inline-flex h-7 w-12 shrink-0 cursor-pointer items-center rounded-full transition-colors disabled:opacity-50",
                enabled ? "bg-emerald-500" : "bg-muted",
              )}
            >
              <span
                className={cn(
                  "inline-block size-5 transform rounded-full bg-white shadow transition-transform",
                  enabled ? "translate-x-6" : "translate-x-1",
                )}
              />
            </button>
          </div>
        ) : (
          <div className="rounded-md border border-border bg-muted/30 p-3 text-[11px] text-muted-foreground">
            Auto-run is managed platform-wide by the super-admin. You can settle
            <span className="font-medium text-foreground"> your own users </span>
            on demand below.
          </div>
        )}

        <Button
          type="button"
          variant="outline"
          className="w-full justify-center gap-2"
          disabled={running}
          onClick={runNow}
        >
          {running ? <Loader2 className="size-4 animate-spin" /> : <Play className="size-4" />}
          {running ? "Running…" : "Run now (my users)"}
        </Button>

        <ul className="space-y-1 text-[11px] text-muted-foreground">
          <li>· Settles only the users you own ({isSuperAdmin ? "your pool" : "your clients & brokers"}).</li>
          <li>· Profit credited / loss debited to each user's wallet.</li>
          <li>· Same side &amp; lots kept; entry price resets, P&amp;L back to 0.</li>
          <li>· "Run now" is idempotent — safe to test before Saturday.</li>
        </ul>
      </CardContent>
    </Card>
  );
}

/* ── Platform-wide SMS OTP switch (SUPER_ADMIN) ──────────────────────────────
 * ON (default): new users verify their mobile with a texted code at signup,
 * and forgot-password texts a reset code. OFF: signup needs no code, nothing
 * is texted, and forgot-password tells the user to contact support — the
 * backend never resets a password without a code. */
const OTP_SWITCH_KEY = "security.sms_otp_enabled";

function OtpSwitchCard() {
  const admin = useAdminAuthStore((s) => s.admin);
  const isSuperAdmin = String(admin?.role || "") === "SUPER_ADMIN";
  const [enabled, setEnabled] = useState<boolean>(true);
  const [loaded, setLoaded] = useState(false);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    if (!isSuperAdmin) return;
    let alive = true;
    SettingsAPI.platformList("security")
      .then((rows) => {
        if (!alive) return;
        const row = (rows || []).find((r: any) => r?.key === OTP_SWITCH_KEY);
        // Default ON when the row has never been written (matches the backend).
        setEnabled(row ? Boolean(row.value) : true);
        setLoaded(true);
      })
      .catch(() => {
        if (alive) setLoaded(true);
      });
    return () => {
      alive = false;
    };
  }, [isSuperAdmin]);

  if (!isSuperAdmin) return null;

  async function toggle(next: boolean) {
    if (!next && !window.confirm("Turn OTP off for the whole platform? Signup will need no mobile code, and users will not be able to reset their password by SMS.")) {
      return;
    }
    setSaving(true);
    try {
      await SettingsAPI.platformSet(OTP_SWITCH_KEY, next);
      setEnabled(next);
      toast.success(next ? "OTP turned on for the platform" : "OTP turned off for the platform");
    } catch (e: any) {
      toast.error(e?.message || "Failed to update setting");
    } finally {
      setSaving(false);
    }
  }

  return (
    <Card className="overflow-hidden">
      <CardHeader>
        <CardTitle className="flex items-center gap-2 text-base">
          <ShieldCheck className="size-4 text-primary" /> SMS OTP
        </CardTitle>
        <CardDescription>Mobile verification codes for the whole platform.</CardDescription>
      </CardHeader>
      <CardContent className="space-y-3">
        <div className="flex items-center justify-between rounded-md border border-border bg-card p-3">
          <div className="min-w-0">
            <div className="text-sm font-semibold">OTP {enabled ? "on" : "off"}</div>
            <div className="text-[11px] text-muted-foreground">
              {enabled ? "Signup and forgot-password send a code by SMS" : "No codes are sent anywhere"}
            </div>
          </div>
          <button
            type="button"
            onClick={() => toggle(!enabled)}
            disabled={!loaded || saving}
            aria-pressed={enabled}
            aria-label={enabled ? "Turn OTP off" : "Turn OTP on"}
            className={cn(
              "relative inline-flex h-7 w-12 shrink-0 cursor-pointer items-center rounded-full transition-colors disabled:opacity-50",
              enabled ? "bg-emerald-500" : "bg-muted",
            )}
          >
            <span
              className={cn(
                "inline-block size-5 transform rounded-full bg-white shadow transition-transform",
                enabled ? "translate-x-6" : "translate-x-1",
              )}
            />
          </button>
        </div>
        <ul className="space-y-1 text-[11px] text-muted-foreground">
          <li>· On (default): new users verify their mobile with a code at signup.</li>
          <li>· On: forgot-password texts a reset code to the registered mobile.</li>
          <li>· Off: signup needs no code; users who forget their password contact support.</li>
        </ul>
      </CardContent>
    </Card>
  );
}

/* ── Per-admin DAILY PLATFORM CHARGE (ADMIN / SUPER_ADMIN) ─────────────────
 * Each admin sets a per-user daily fee for THEIR OWN users. Default OFF. When
 * on, the leader sweep debits the amount from each active user's main wallet
 * once/day and credits it to this admin. */
function PlatformChargeCard() {
  const admin = useAdminAuthStore((s) => s.admin);
  const role = String(admin?.role || "");
  const canSee = role === "SUPER_ADMIN" || role === "ADMIN";

  const [enabled, setEnabled] = useState(false);
  const [amount, setAmount] = useState("0");
  const [loaded, setLoaded] = useState(false);
  const [saving, setSaving] = useState(false);
  const [toggling, setToggling] = useState(false);

  useEffect(() => {
    if (!canSee) return;
    let alive = true;
    SettingsAPI.platformMaintenance()
      .then((d) => {
        if (!alive) return;
        setEnabled(Boolean(d.platform_charge_enabled));
        setAmount(String(Number(d.platform_charge_amount || 0)));
        setLoaded(true);
      })
      .catch(() => alive && setLoaded(true));
    return () => {
      alive = false;
    };
  }, [canSee]);

  if (!canSee) return null;

  async function toggle(next: boolean) {
    setToggling(true);
    try {
      await SettingsAPI.setPlatformMaintenance({ platform_charge_enabled: next });
      setEnabled(next);
      toast.success(next ? "Platform charge enabled" : "Platform charge disabled");
    } catch (e: any) {
      toast.error(e?.message || "Failed to update");
    } finally {
      setToggling(false);
    }
  }

  async function saveAmount() {
    const amt = Number(amount);
    if (!Number.isFinite(amt) || amt < 0) {
      toast.error("Enter a valid amount");
      return;
    }
    setSaving(true);
    try {
      const d = await SettingsAPI.setPlatformMaintenance({ platform_charge_amount: amt });
      setAmount(String(Number(d.platform_charge_amount || 0)));
      toast.success("Charge amount saved");
    } catch (e: any) {
      toast.error(e?.message || "Failed to save");
    } finally {
      setSaving(false);
    }
  }

  return (
    <Card className="overflow-hidden">
      <CardHeader>
        <CardTitle className="flex items-center gap-2 text-base">
          <Coins className="size-4 text-primary" /> Platform charge (per user / day)
        </CardTitle>
        <CardDescription>
          {role === "SUPER_ADMIN"
            ? "A daily fee charged to every active user on the platform and credited to you (real users only). If a sub-admin turns on their own charge, their users pay that one instead, never both. Off by default."
            : "A daily fee charged to each of your active users. Off by default."}
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-3">
        <div className="flex items-center justify-between rounded-md border border-border bg-card p-3">
          <div className="min-w-0">
            <div className="text-sm font-semibold">Daily charge</div>
            <div className="text-[11px] text-muted-foreground">
              {enabled ? "On — charged every day per user" : "Off — no charge"}
            </div>
          </div>
          <button
            type="button"
            onClick={() => toggle(!enabled)}
            disabled={!loaded || toggling}
            aria-pressed={enabled}
            className={cn(
              "relative inline-flex h-7 w-12 shrink-0 cursor-pointer items-center rounded-full transition-colors disabled:opacity-50",
              enabled ? "bg-emerald-500" : "bg-muted",
            )}
          >
            <span
              className={cn(
                "inline-block size-5 transform rounded-full bg-white shadow transition-transform",
                enabled ? "translate-x-6" : "translate-x-1",
              )}
            />
          </button>
        </div>

        <div className="space-y-1.5">
          <label className="text-[11px] font-medium text-muted-foreground">Amount per user / day (🪙)</label>
          <div className="flex gap-2">
            <Input
              value={amount}
              onChange={(e) => setAmount(e.target.value.replace(/[^\d.]/g, ""))}
              inputMode="decimal"
              placeholder="0.00"
              className="h-9 font-tabular"
              disabled={!loaded}
            />
            <Button type="button" onClick={saveAmount} disabled={saving || !loaded} className="h-9">
              {saving ? <Loader2 className="size-4 animate-spin" /> : <Check className="size-4" />}
              Save
            </Button>
          </div>
        </div>

        <ul className="space-y-1 text-[11px] text-muted-foreground">
          <li>· Charged once per day per active user: main wallet first, then the trading wallets.</li>
          <li>· Users who can't cover it pay only what they have (never negative). Demo IDs pay from their demo balance; that never reaches any wallet.</li>
          <li>
            · Collected amount is credited to {role === "SUPER_ADMIN" ? "your main wallet" : "the super admin's wallet"}.
          </li>
        </ul>
      </CardContent>
    </Card>
  );
}

/* ── Per-admin ZERO-BALANCE AUTO-CLOSE (ADMIN / SUPER_ADMIN) ───────────────
 * When on, a user of this admin whose whole balance has been 🪙0 for ≥7 days
 * (and holds no open position) is soft-closed (status CLOSED, recoverable). */
function ZeroBalanceAutocloseCard() {
  const admin = useAdminAuthStore((s) => s.admin);
  const role = String(admin?.role || "");
  const canSee = role === "SUPER_ADMIN" || role === "ADMIN";

  const [enabled, setEnabled] = useState(false);
  const [loaded, setLoaded] = useState(false);
  const [toggling, setToggling] = useState(false);

  useEffect(() => {
    if (!canSee) return;
    let alive = true;
    SettingsAPI.platformMaintenance()
      .then((d) => {
        if (!alive) return;
        setEnabled(Boolean(d.zero_balance_autoclose_enabled));
        setLoaded(true);
      })
      .catch(() => alive && setLoaded(true));
    return () => {
      alive = false;
    };
  }, [canSee]);

  if (!canSee) return null;

  async function toggle(next: boolean) {
    setToggling(true);
    try {
      await SettingsAPI.setPlatformMaintenance({ zero_balance_autoclose_enabled: next });
      setEnabled(next);
      toast.success(next ? "Auto-close enabled" : "Auto-close disabled");
    } catch (e: any) {
      toast.error(e?.message || "Failed to update");
    } finally {
      setToggling(false);
    }
  }

  return (
    <Card className="overflow-hidden">
      <CardHeader>
        <CardTitle className="flex items-center gap-2 text-base">
          <UserX className="size-4 text-primary" /> Zero-balance auto-close
        </CardTitle>
        <CardDescription>
          A user with 🪙0 balance for 7 days is automatically closed (blocked,
          recoverable — not deleted). Off by default.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-3">
        <div className="flex items-center justify-between rounded-md border border-border bg-card p-3">
          <div className="min-w-0">
            <div className="text-sm font-semibold">Auto-close after 7 days</div>
            <div className="text-[11px] text-muted-foreground">
              {enabled ? "On — empty accounts closed after 7 days" : "Off — accounts stay"}
            </div>
          </div>
          <button
            type="button"
            onClick={() => toggle(!enabled)}
            disabled={!loaded || toggling}
            aria-pressed={enabled}
            className={cn(
              "relative inline-flex h-7 w-12 shrink-0 cursor-pointer items-center rounded-full transition-colors disabled:opacity-50",
              enabled ? "bg-emerald-500" : "bg-muted",
            )}
          >
            <span
              className={cn(
                "inline-block size-5 transform rounded-full bg-white shadow transition-transform",
                enabled ? "translate-x-6" : "translate-x-1",
              )}
            />
          </button>
        </div>
        <ul className="space-y-1 text-[11px] text-muted-foreground">
          <li>· "🪙0" = main + all segment wallets empty, no open position.</li>
          <li>· 7-day clock resets the moment any money returns.</li>
          <li>· Closed = login blocked; you can reactivate anytime (data kept).</li>
        </ul>
      </CardContent>
    </Card>
  );
}
