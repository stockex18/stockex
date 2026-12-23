"use client";

import { Suspense, useEffect, useState } from "react";
import { PageTourAuto } from "@/components/tour/PageTourAuto";
import Link from "next/link";
import { useQuery } from "@tanstack/react-query";
import { toast } from "sonner";
import {
  PiArrowLeft as ArrowLeft,
  PiBell as Bell,
  PiBellRinging as BellRinging,
  PiBank as Building2,
  PiCaretRight as ChevronRight,
  PiCreditCard as CreditCard,
  PiFileText as FileText,
  PiGift as Gift,
  PiQuestion as HelpCircle,
  PiIdentificationCard as IdCard,
  PiKey as KeyRound,
  PiLock as Lock,
  PiSignOut as LogOut,
  PiEnvelopeSimple as Mail,
  PiChatCircle as MessageCircle,
  PiPalette as Palette,
  PiReceipt as ReceiptText,
  PiShield as Shield,
  PiShieldCheck as ShieldCheck,
  PiShieldSlash as ShieldOff,
  PiUser as UserIcon,
  PiWallet as WalletIcon,
} from "react-icons/pi";
import { ProfileAPI, AuthAPI, type BrokerOption } from "@/lib/api";
import { BrokerPicker } from "@/components/common/BrokerPicker";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { ThemeToggle } from "@/components/common/ThemeToggle";
import { useAuthStore } from "@/stores/authStore";
import {
  buildMailtoUrl,
  buildWhatsappUrl,
  useSupportContacts,
} from "@/lib/useSupport";
import { brokerTitle, cn } from "@/lib/utils";
import { PageSkeleton } from "@/components/common/Skeleton";

/**
 * Mobile-first profile screen modelled on Zerodha Kite / Groww — a
 * clean avatar header on top followed by grouped list sections
 * (Account, Security, Preferences, Support, About). Tapping any row
 * drills into a sub-screen (rendered in this same component, gated by
 * `subView` state) so the flow feels like a real mobile-app navigation
 * stack while staying on the single `/profile` route. Desktop keeps the
 * same screens but renders them stacked in a single column for now —
 * the visual treatment scales up cleanly.
 *
 * Replaces the earlier tab-based profile that the user called out as
 * "bekar sa hai yrr" — sections were a flat horizontal tab strip and
 * the cards inside felt like an admin form, not a consumer profile.
 */
type SubView =
  | "main"
  | "personal"
  | "broker"
  | "security"
  | "appearance"
  | "support";

export default function ProfilePage() {
  // The persisted login user (zustand `nb.auth`) is our offline-safe seed.
  // It carries every field the main profile screen renders (name, code,
  // email, status, role, is_demo, 2FA), so we can paint a correct profile
  // instantly and never show the error wall while a logged-in user's
  // /users/me round-trip is in flight or briefly fails on a weak network.
  const storeUser = useAuthStore((s) => s.user);
  const {
    data: fetched,
    refetch,
    isLoading,
  } = useQuery({
    queryKey: ["me"],
    queryFn: () => ProfileAPI.me(),
    // Seed from the persisted login user so the screen is populated on the
    // very first paint. `initialDataUpdatedAt: 0` marks it stale so a fresh
    // /users/me still fetches immediately on mount to fill the extra fields
    // (kyc, created_at, last_login_at, …).
    initialData: storeUser ? (storeUser as any) : undefined,
    initialDataUpdatedAt: 0,
    // Profile was the ONLY screen backed by a single one-shot fetch with no
    // poll — every other page (positions 2s / orders 4s / wallet 10s) self-
    // heals a transient mobile-network blip on its next tick, so the blip is
    // invisible there. On Profile that one failed fetch stuck on "Could not
    // load profile" until a manual Retry that also failed on weak signal
    // ("bar bar problem"). Give it the same safety net: keep it gently
    // refreshing and recover on focus / reconnect.
    refetchOnWindowFocus: true,
    refetchOnReconnect: true,
    refetchInterval: 30_000,
  });
  // Prefer the freshest server copy; fall back to the persisted login user
  // so a logged-in client always sees their profile, never a dead wall.
  const me = fetched ?? storeUser;

  const [subView, setSubView] = useState<SubView>("main");
  const [name, setName] = useState("");
  // Own email / mobile are editable too (client request, 23 Dec 2026).
  const [email, setEmail] = useState("");
  const [mobile, setMobile] = useState("");
  useEffect(() => {
    if (me?.full_name) setName(me.full_name);
  }, [me?.full_name]);
  useEffect(() => {
    setEmail(me?.email ?? "");
    setMobile(me?.mobile ?? "");
  }, [me?.email, me?.mobile]);

  // Only a genuinely-logged-out state (no cached user AND nothing fetched)
  // shows the loader / error wall now.
  if (!me && isLoading) return <PageSkeleton />;
  if (!me) return (
    <div className="flex flex-col items-center gap-3 py-12 text-center">
      <p className="text-sm text-muted-foreground">Could not load profile. Please try again.</p>
      <button
        type="button"
        onClick={() => void refetch()}
        className="rounded-lg bg-primary px-4 py-2 text-sm font-medium text-primary-foreground hover:bg-primary/90"
      >
        Retry
      </button>
    </div>
  );

  // ── Sub-screens ─────────────────────────────────────────────────
  if (subView !== "main") {
    return (
      <SubScreen
        title={subViewTitle(subView)}
        onBack={() => setSubView("main")}
      >
        {subView === "personal" && (
          <PersonalForm
            me={me}
            name={name}
            setName={setName}
            email={email}
            setEmail={setEmail}
            mobile={mobile}
            setMobile={setMobile}
            onSave={() => save({ name, email, mobile, me }, refetch)}
          />
        )}
        {subView === "broker" && <BrokerForm me={me} onDone={refetch} />}
        {subView === "security" && <SecurityForm me={me} />}
        {subView === "appearance" && <AppearanceForm />}
        {subView === "support" && <SupportLinks />}
      </SubScreen>
    );
  }

  // ── Main screen ────────────────────────────────────────────────
  return (
    <div className="space-y-4 pb-2">
      <Suspense fallback={null}>
        <PageTourAuto id="profile" />
      </Suspense>
      <ProfileHeader me={me} />

      {/* Earn — surfaced near the top because the mobile bottom nav and
          the rest of this screen had NO path to /referral, leaving the
          "Refer & Earn" page unreachable on phones. */}
      <ListGroup title="Earn" tour="pf-earn">
        <ListRowLink
          icon={Gift}
          tone="buy"
          label="Refer & Earn"
          sub="Share your code, earn rewards"
          href="/referral"
        />
      </ListGroup>

      <ListGroup title="Account" tour="pf-account">
        <ListRow
          icon={UserIcon}
          tone="primary"
          label="Personal information"
          sub="Name, email, mobile, user code"
          onClick={() => setSubView("personal")}
        />
        <ListRow
          icon={Building2}
          tone="primary"
          label="Your broker"
          sub={me?.broker ? `${brokerTitle(me.broker)}${me.broker.city ? " · " + me.broker.city : ""}` : me?.can_change_broker === false ? "No broker set" : "Choose / switch your broker"}
          onClick={() => setSubView("broker")}
        />
        <ListRowLink
          icon={WalletIcon}
          tone="buy"
          label="Wallet"
          sub="Deposit, withdraw, balance"
          href="/wallet"
        />
        <ListRowLink
          icon={CreditCard}
          tone="primary"
          label="Bank accounts"
          sub="Linked payout accounts"
          // Was /wallet#bank — the wallet page has no `bank` anchor (its
          // `bankOpen` dialog state is declared but never rendered), so
          // the hash resolved to nothing. Land on the wallet itself until
          // a bank-accounts section exists to jump to.
          href="/wallet"
        />
      </ListGroup>

      <ListGroup title="Trading & reports" tour="pf-reports">
        <ListRowLink
          icon={ReceiptText}
          tone="primary"
          label="Reports"
          sub="P&L · Tradebook · Margin · Brokerage · Tax"
          href="/reports/pnl"
        />
        <ListRowLink
          icon={BellRinging}
          tone="buy"
          label="Price alerts"
          sub="Get told when a price is reached"
          href="/alerts"
        />
        <ListRowLink
          icon={Bell}
          tone="warn"
          label="Notifications"
          sub="Alerts, account activity · phone notifications"
          href="/notifications"
        />
        <ListRowLink
          icon={FileText}
          tone="muted"
          label="Ledger"
          sub="Cash entries, charges"
          href="/ledger"
        />
      </ListGroup>

      <ListGroup title="Security" tour="pf-security">
        <ListRow
          icon={KeyRound}
          tone="primary"
          label="Change password"
          sub="Update your account password"
          onClick={() => setSubView("security")}
        />
        <ListRowLink
          icon={Shield}
          tone={me.two_fa_enabled ? "buy" : "warn"}
          label="Two-factor authentication"
          sub={me.two_fa_enabled ? "Enabled" : "Add a second login step"}
          badge={me.two_fa_enabled ? "On" : "Off"}
          badgeTone={me.two_fa_enabled ? "buy" : "warn"}
          href="/2fa"
        />
      </ListGroup>

      <ListGroup title="Preferences" tour="pf-prefs">
        <ListRow
          icon={Palette}
          tone="primary"
          label="Appearance"
          sub="Switch between light and dark theme"
          onClick={() => setSubView("appearance")}
        />
      </ListGroup>

      <ListGroup title="Support" tour="pf-support">
        <ListRow
          icon={HelpCircle}
          tone="info"
          label="Help & support"
          sub="WhatsApp · email"
          onClick={() => setSubView("support")}
        />
      </ListGroup>

      <ListGroup title="About" tour="pf-about">
        <ListRowLink
          icon={FileText}
          tone="muted"
          label="Terms of service"
          href="/about"
        />
        <ListRowLink
          icon={FileText}
          tone="muted"
          label="Privacy policy"
          // Was /about#privacy — /about has no `privacy` anchor, so the
          // row just dumped you at the top of About. There is a real
          // /privacy page.
          href="/privacy"
        />
      </ListGroup>

      <SignOutRow />

      <p className="px-1 pb-4 pt-2 text-center text-[10px] text-muted-foreground">
        StockEx · v1.0.0
      </p>
    </div>
  );
}

function subViewTitle(v: SubView): string {
  switch (v) {
    case "personal":
      return "Personal information";
    case "broker":
      return "Your broker";
    case "security":
      return "Security";
    case "appearance":
      return "Appearance";
    case "support":
      return "Help & support";
    default:
      return "Profile";
  }
}

/* ── Broker view — current broker + switch (searchable by city) ──────── */
function BrokerForm({ me, onDone }: { me: any; onDone: () => any }) {
  const [saving, setSaving] = useState(false);
  const [picked, setPicked] = useState<BrokerOption | null>(null);
  const current = me?.broker;

  async function change() {
    if (!picked) return;
    setSaving(true);
    try {
      await ProfileAPI.changeBroker(picked.id);
      toast.success(`Switched to ${brokerTitle(picked)}`);
      setPicked(null);
      await onDone();
    } catch (e: any) {
      toast.error(e?.message || "Could not switch broker");
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="space-y-4">
      <div className="rounded-2xl border border-border/60 bg-card p-4">
        <div className="text-[11px] font-semibold uppercase tracking-wider text-muted-foreground">Current broker</div>
        {current ? (
          <div className="mt-1.5 flex items-center gap-2">
            <span className="grid size-9 shrink-0 place-items-center rounded-xl bg-primary/10 text-primary">
              <Building2 className="size-4" />
            </span>
            <div className="min-w-0">
              <div className="truncate font-bold">{brokerTitle(current)}</div>
              <div className="flex flex-wrap items-center gap-x-2 text-[11px] text-muted-foreground">
                {current.city && <span>{current.city}</span>}
                <span className="font-mono">{current.user_code}</span>
              </div>
            </div>
          </div>
        ) : (
          <div className="mt-1 text-sm text-muted-foreground">No broker set.</div>
        )}
      </div>

      {/* Clients of an owner with sign-ups closed can't switch (the server
          refuses it too): they stay with the broker who added them. */}
      {me?.can_change_broker !== false && (
      <div className="space-y-2">
        <div className="text-[11px] font-semibold uppercase tracking-wider text-muted-foreground">Switch broker</div>
        <BrokerPicker value={picked?.id ?? null} onSelect={setPicked} gender={me?.gender ?? null} />
        <Button
          className="w-full"
          disabled={!picked || saving || picked.id === me?.assigned_broker_id}
          loading={saving}
          onClick={change}
        >
          {picked
            ? picked.id === me?.assigned_broker_id
              ? "Already your broker"
              : `Switch to ${brokerTitle(picked)}`
            : "Pick a broker to switch"}
        </Button>
        <p className="text-center text-[11px] text-muted-foreground">
          Changing your broker affects future attribution only — your wallet, positions & history stay the same.
        </p>
      </div>
      )}
    </div>
  );
}

// ─────────────────────────────────────────────────────────────────
// Header
// ─────────────────────────────────────────────────────────────────
function ProfileHeader({ me }: { me: any }) {
  const initials = (me.full_name || me.user_code || "U")
    .split(" ")
    .map((s: string) => s[0])
    .filter(Boolean)
    .slice(0, 2)
    .join("")
    .toUpperCase();
  return (
    <section data-tour="pf-header" className="relative overflow-hidden rounded-2xl border border-primary/30 bg-card shadow-sm">
      <span aria-hidden className="pointer-events-none absolute -right-10 -top-14 size-44 rounded-full bg-primary/25 blur-3xl" />
      <span aria-hidden className="pointer-events-none absolute -bottom-16 -left-10 size-36 rounded-full bg-primary/10 blur-3xl" />
      <div className="relative flex items-center gap-4 px-4 py-5">
        <div className="grid size-16 shrink-0 place-items-center rounded-full bg-gradient-to-br from-brand-300 via-brand-400 to-brand-500 text-xl font-extrabold text-neutral-900 shadow-lg shadow-brand-500/30 ring-4 ring-card">
          {initials}
        </div>
        <div className="min-w-0 flex-1">
          <h1 className="truncate text-lg font-extrabold tracking-tight">{me.full_name}</h1>
          <p className="mt-0.5 truncate text-[11px] font-semibold text-muted-foreground">
            <span className="font-mono text-foreground/80">{me.user_code}</span>
            {me.email ? ` · ${me.email}` : ""}
          </p>
          <div className="mt-2 flex flex-wrap items-center gap-1.5">
            <Pill tone={me.status === "ACTIVE" ? "buy" : "muted"}>{me.status}</Pill>
            <Pill tone="primary">{me.role}</Pill>
            {me.is_demo && <Pill tone="warn">DEMO</Pill>}
          </div>
        </div>
      </div>
    </section>
  );
}

// ─────────────────────────────────────────────────────────────────
// List primitives
// ─────────────────────────────────────────────────────────────────
function ListGroup({
  title,
  tour,
  children,
}: {
  title: string;
  /** data-tour marker for the page tour */
  tour?: string;
  children: React.ReactNode;
}) {
  return (
    <section data-tour={tour}>
      <h2 className="px-1 pb-1.5 pt-1 text-[11px] font-bold uppercase tracking-[0.12em] text-muted-foreground">
        {title}
      </h2>
      <div className="overflow-hidden rounded-2xl border border-border bg-card shadow-sm">
        <ul className="divide-y divide-border">{children}</ul>
      </div>
    </section>
  );
}

type Tone = "primary" | "buy" | "sell" | "warn" | "info" | "muted";
// Line icons stay neutral like the reference; only a status tone colours one.
const TONE_FG: Record<Tone, string> = {
  primary: "text-primary",
  buy: "text-buy",
  sell: "text-sell",
  warn: "text-amber-500",
  info: "text-info",
  muted: "text-muted-foreground",
};
const BADGE_TONE: Record<Tone, string> = {
  primary: "bg-primary/15 text-primary",
  buy: "bg-buy/15 text-buy",
  sell: "bg-sell/15 text-sell",
  warn: "bg-amber-500/20 text-amber-700 dark:text-amber-400",
  info: "bg-info/15 text-info",
  muted: "bg-muted text-muted-foreground",
};

function RowInner({
  icon: Icon,
  tone = "primary",
  label,
  sub,
  badge,
  badgeTone = "muted",
}: {
  icon: any;
  tone?: Tone;
  label: string;
  sub?: string;
  badge?: string | null;
  badgeTone?: Tone;
}) {
  return (
    <>
      <Icon className={cn("size-5 shrink-0", tone === "primary" || tone === "muted" ? "text-foreground/80" : TONE_FG[tone])} />
      <div className="min-w-0 flex-1">
        <div className="truncate text-[13.5px] font-bold text-foreground">{label}</div>
        {sub && (
          <div className="mt-0.5 truncate text-[11px] text-muted-foreground">{sub}</div>
        )}
      </div>
      {badge && (
        <span
          className={cn(
            "rounded-full px-2 py-0.5 text-[10px] font-bold uppercase tracking-wider",
            BADGE_TONE[badgeTone],
          )}
        >
          {badge}
        </span>
      )}
      <ChevronRight className="size-4 shrink-0 text-muted-foreground" />
    </>
  );
}

function ListRow(props: {
  icon: any;
  tone?: Tone;
  label: string;
  sub?: string;
  badge?: string | null;
  badgeTone?: Tone;
  onClick: () => void;
}) {
  const { onClick, ...rest } = props;
  return (
    <li>
      <button
        type="button"
        onClick={onClick}
        className="flex w-full items-center gap-3 px-4 py-3 text-left transition-colors hover:bg-muted/30 active:bg-muted/50"
      >
        <RowInner {...rest} />
      </button>
    </li>
  );
}

function ListRowLink(props: {
  icon: any;
  tone?: Tone;
  label: string;
  sub?: string;
  badge?: string | null;
  badgeTone?: Tone;
  href: string;
}) {
  const { href, ...rest } = props;
  return (
    <li>
      <Link
        href={href}
        className="flex w-full items-center gap-3 px-4 py-3 text-left transition-colors hover:bg-muted/30 active:bg-muted/50"
      >
        <RowInner {...rest} />
      </Link>
    </li>
  );
}

function SignOutRow() {
  const logout = useAuthStore((s) => s.logout);
  async function go() {
    try {
      await logout();
    } finally {
      window.location.href = "/login";
    }
  }
  return (
    <button
      data-tour="pf-signout"
      type="button"
      onClick={go}
      className="flex w-full items-center justify-center gap-2 rounded-2xl border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm font-extrabold text-destructive transition-colors hover:bg-destructive/15"
    >
      <LogOut className="size-5" />
      Logout
    </button>
  );
}

// ─────────────────────────────────────────────────────────────────
// Sub-screen frame
// ─────────────────────────────────────────────────────────────────
function SubScreen({
  title,
  onBack,
  children,
}: {
  title: string;
  onBack: () => void;
  children: React.ReactNode;
}) {
  return (
    <div className="space-y-4">
      <div className="flex items-center gap-2 pb-1">
        <button
          type="button"
          onClick={onBack}
          className="grid size-9 place-items-center rounded-full border border-border bg-card text-muted-foreground hover:bg-muted/40"
          aria-label="Back"
        >
          <ArrowLeft className="size-4" />
        </button>
        <h1 className="text-base font-semibold">{title}</h1>
      </div>
      {children}
    </div>
  );
}

// ─────────────────────────────────────────────────────────────────
// Personal info form
// ─────────────────────────────────────────────────────────────────
function PersonalForm({
  me,
  name,
  setName,
  email,
  setEmail,
  mobile,
  setMobile,
  onSave,
}: {
  me: any;
  name: string;
  setName: (v: string) => void;
  email: string;
  setEmail: (v: string) => void;
  mobile: string;
  setMobile: (v: string) => void;
  onSave: () => void;
}) {
  return (
    <section className="rounded-xl border border-border bg-card p-4">
      <div className="space-y-4">
        <Field label="Full name">
          <Input value={name} onChange={(e) => setName(e.target.value)} className="h-11" />
        </Field>
        <Field label="Email">
          <Input
            type="email"
            autoComplete="email"
            value={email}
            onChange={(e) => setEmail(e.target.value)}
            className="h-11"
          />
        </Field>
        <Field label="Mobile">
          <Input
            inputMode="numeric"
            autoComplete="tel"
            value={mobile}
            onChange={(e) => setMobile(e.target.value.replace(/[^\d+]/g, "").slice(0, 13))}
            className="h-11"
          />
        </Field>
        <p className="-mt-2 text-[11px] text-muted-foreground">
          You log in with your email or mobile — after changing them, use the new one.
        </p>
        <ReadRow
          icon={IdCard}
          label="User code"
          value={<span className="font-mono">{me.user_code}</span>}
        />
        <div className="grid grid-cols-2 gap-3">
          <Fact label="Account" value={me.is_demo ? "Demo" : "Live"} />
          <Fact label="Role" value={me.role} />
          <Fact
            label="Status"
            value={me.status}
            tone={me.status === "ACTIVE" ? "buy" : "muted"}
          />
          <Fact
            label="2FA"
            value={me.two_fa_enabled ? "Enabled" : "Disabled"}
            tone={me.two_fa_enabled ? "buy" : "muted"}
          />
          {me.last_login_at && (
            <Fact
              label="Last login"
              value={new Date(me.last_login_at).toLocaleString("en-IN", {
                dateStyle: "medium",
                timeStyle: "short",
              })}
              wide
            />
          )}
          {me.created_at && (
            <Fact
              label="Joined"
              value={new Date(me.created_at).toLocaleDateString("en-IN", {
                day: "numeric",
                month: "long",
                year: "numeric",
              })}
              wide
            />
          )}
        </div>
        <div className="pt-1">
          <Button onClick={onSave}>Save changes</Button>
        </div>
      </div>
    </section>
  );
}

// ─────────────────────────────────────────────────────────────────
// Security form
// ─────────────────────────────────────────────────────────────────
function SecurityForm({ me }: { me: any }) {
  const [pwd, setPwd] = useState({ current_password: "", new_password: "" });
  const [busy, setBusy] = useState(false);

  async function changePassword() {
    if (pwd.new_password.length < 8) return toast.error("Min 8 characters");
    setBusy(true);
    try {
      await AuthAPI.changePassword(pwd);
      toast.success("Password changed");
      setPwd({ current_password: "", new_password: "" });
    } catch (e: any) {
      toast.error(e.message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="space-y-4">
      <section className="rounded-xl border border-border bg-card p-4">
        <h3 className="mb-3 flex items-center gap-2 text-sm font-semibold">
          <Lock className="size-4 text-primary" /> Change password
        </h3>
        <div className="space-y-3">
          <Field label="Current password">
            <Input
              type="password"
              value={pwd.current_password}
              onChange={(e) =>
                setPwd((p) => ({ ...p, current_password: e.target.value }))
              }
              className="h-11"
            />
          </Field>
          <Field label="New password">
            <Input
              type="password"
              value={pwd.new_password}
              onChange={(e) => setPwd((p) => ({ ...p, new_password: e.target.value }))}
              className="h-11"
            />
            <p className="text-[11px] text-muted-foreground">Minimum 8 characters.</p>
          </Field>
          <Button onClick={changePassword} loading={busy} className="w-full">
            <KeyRound className="size-4" /> Update password
          </Button>
        </div>
      </section>

      <section className="rounded-xl border border-border bg-card p-4">
        <h3 className="mb-3 flex items-center gap-2 text-sm font-semibold">
          <Shield className="size-4 text-primary" /> Two-factor authentication
        </h3>
        <div className="flex items-start gap-3 rounded-lg border border-border bg-muted/20 p-3">
          <div
            className={cn(
              "grid size-10 shrink-0 place-items-center rounded-full",
              me.two_fa_enabled ? "bg-buy/15 text-buy" : "bg-muted text-muted-foreground",
            )}
          >
            {me.two_fa_enabled ? (
              <ShieldCheck className="size-5" />
            ) : (
              <ShieldOff className="size-5" />
            )}
          </div>
          <div className="min-w-0 flex-1">
            <div className="text-sm font-semibold">
              2FA is {me.two_fa_enabled ? "enabled" : "disabled"}
            </div>
            <p className="mt-1 text-[11px] text-muted-foreground">
              {me.two_fa_enabled
                ? "Authenticator app is required at login."
                : "Protect your account by requiring a 6-digit code from an authenticator app on every login."}
            </p>
          </div>
        </div>
        <div className="mt-3">
          <Button asChild variant={me.two_fa_enabled ? "outline" : "default"} className="w-full">
            <a href="/2fa">{me.two_fa_enabled ? "Manage 2FA" : "Set up 2FA"}</a>
          </Button>
        </div>
      </section>
    </div>
  );
}

// ─────────────────────────────────────────────────────────────────
// Appearance + Support
// ─────────────────────────────────────────────────────────────────
function AppearanceForm() {
  return (
    <section className="rounded-xl border border-border bg-card p-4">
      <div className="flex items-center justify-between gap-3">
        <div className="flex items-center gap-3">
          <div className="grid size-10 place-items-center rounded-xl bg-primary/12 text-primary">
            <Palette className="size-5" />
          </div>
          <div className="min-w-0">
            <div className="text-sm font-medium">Theme</div>
            <p className="text-[11px] text-muted-foreground">
              Switch between light and dark
            </p>
          </div>
        </div>
        <ThemeToggle />
      </div>
    </section>
  );
}

function SupportLinks() {
  const { data: support } = useSupportContacts();
  const waUrl = buildWhatsappUrl(
    support?.whatsapp,
    "Hi, I need help with my StockEx account",
  );
  const mailUrl = buildMailtoUrl(support?.email, {
    subject: "StockEx support request",
  });
  if (!waUrl && !mailUrl) {
    return (
      <section className="rounded-xl border border-border bg-card p-6 text-center text-sm text-muted-foreground">
        Support channels haven't been configured yet. Please contact your broker.
      </section>
    );
  }
  return (
    <section className="overflow-hidden rounded-xl border border-border bg-card">
      <ul className="divide-y divide-border">
        {waUrl && (
          <li>
            <a
              href={waUrl}
              target="_blank"
              rel="noopener noreferrer"
              className="flex items-center gap-3 px-3 py-3 transition-colors hover:bg-muted/30"
            >
              <div className="grid size-10 place-items-center rounded-xl bg-[#25D366]/15 text-[#25D366]">
                <MessageCircle className="size-5" />
              </div>
              <div className="min-w-0 flex-1">
                <div className="text-sm font-medium">WhatsApp support</div>
                <p className="truncate text-[11px] text-muted-foreground">
                  {support?.whatsapp}
                </p>
              </div>
              <ChevronRight className="size-4 text-muted-foreground" />
            </a>
          </li>
        )}
        {mailUrl && (
          <li>
            <a
              href={mailUrl}
              className="flex items-center gap-3 px-3 py-3 transition-colors hover:bg-muted/30"
            >
              <div className="grid size-10 place-items-center rounded-xl bg-primary/12 text-primary">
                <Mail className="size-5" />
              </div>
              <div className="min-w-0 flex-1">
                <div className="text-sm font-medium">Email support</div>
                <p className="truncate text-[11px] text-muted-foreground">
                  {support?.email}
                </p>
              </div>
              <ChevronRight className="size-4 text-muted-foreground" />
            </a>
          </li>
        )}
      </ul>
    </section>
  );
}

// ─────────────────────────────────────────────────────────────────
// Save helper + atoms
// ─────────────────────────────────────────────────────────────────
async function save(
  { name, email, mobile, me }: { name: string; email: string; mobile: string; me: any },
  refetch: () => any,
) {
  // Only what changed is sent; the server validates email / mobile and
  // refuses one already used by another account.
  const body: Record<string, string> = { full_name: name };
  if (email.trim() && email.trim().toLowerCase() !== String(me?.email ?? "").toLowerCase()) body.email = email.trim();
  if (mobile.trim() && mobile.trim() !== String(me?.mobile ?? "")) body.mobile = mobile.trim();
  try {
    await ProfileAPI.update(body);
    toast.success("Profile updated");
    refetch();
  } catch (e: any) {
    toast.error(e.message);
  }
}

function Field({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="space-y-1.5">
      <Label className="text-xs font-medium">{label}</Label>
      {children}
    </div>
  );
}

function ReadRow({
  icon: Icon,
  label,
  value,
}: {
  icon: any;
  label: string;
  value: React.ReactNode;
}) {
  return (
    <div className="flex items-center gap-3 rounded-lg border border-border bg-muted/20 px-3 py-2.5 text-sm">
      <Icon className="size-4 shrink-0 text-muted-foreground" />
      <div className="min-w-0 flex-1">
        <div className="text-[10px] uppercase tracking-wider text-muted-foreground">
          {label}
        </div>
        <div className="truncate text-sm">{value}</div>
      </div>
    </div>
  );
}

function Fact({
  label,
  value,
  tone,
  wide,
}: {
  label: string;
  value: React.ReactNode;
  tone?: "buy" | "muted";
  wide?: boolean;
}) {
  return (
    <div
      className={cn(
        "rounded-lg border border-border bg-muted/20 px-3 py-2",
        wide && "col-span-2",
      )}
    >
      <div className="text-[10px] uppercase tracking-wider text-muted-foreground">
        {label}
      </div>
      <div
        className={cn(
          "mt-0.5 text-sm font-semibold",
          tone === "buy" && "text-buy",
          tone === "muted" && "text-muted-foreground",
        )}
      >
        {value}
      </div>
    </div>
  );
}

function Pill({
  children,
  tone,
}: {
  children: React.ReactNode;
  tone: "primary" | "buy" | "warn" | "muted";
}) {
  const tones: Record<string, string> = {
    primary: "bg-primary/15 text-primary",
    buy: "bg-buy/15 text-buy",
    warn: "bg-amber-500/15 text-amber-600 dark:text-amber-400",
    muted: "bg-muted text-muted-foreground",
  };
  return (
    <span
      className={cn(
        "rounded-full px-2 py-0.5 text-[10px] font-bold uppercase tracking-wider",
        tones[tone],
      )}
    >
      {children}
    </span>
  );
}

