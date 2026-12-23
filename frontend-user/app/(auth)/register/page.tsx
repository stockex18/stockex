"use client";

import { Suspense, useEffect, useState } from "react";
import { useRouter, useSearchParams } from "next/navigation";
import { useBranding, useSignupClosed } from "@/lib/branding-context";
import Link from "next/link";
import { useQuery } from "@tanstack/react-query";
import { useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { z } from "zod";
import { toast } from "sonner";
import { Check, Eye, EyeOff, X, User, Mail, Phone, Lock, Building2, MapPin, Gift, ShieldCheck, Search, UserCog } from "lucide-react";
import { PiGenderFemaleBold, PiGenderMaleBold } from "react-icons/pi";
import { AuthAPI, ApiError, type BrokerOption, type ClientGender, type SignupAdminOption } from "@/lib/api";
import { useAuthStore } from "@/stores/authStore";
import { BrokerPicker, GENDER_TONE } from "@/components/common/BrokerPicker";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { brokerTitle, cn } from "@/lib/utils";

const schema = z.object({
  full_name: z.string().min(2, "Enter your full name").max(128),
  email: z.string().email("Invalid email"),
  mobile: z
    .string()
    .regex(/^[6-9]\d{9}$/, "10-digit Indian mobile starting 6/7/8/9"),
  password: z
    .string()
    .min(8, "Minimum 8 characters")
    .regex(/[A-Z]/, "Must contain an uppercase letter")
    .regex(/[a-z]/, "Must contain a lowercase letter")
    .regex(/\d/, "Must contain a digit")
    .regex(/[^A-Za-z0-9]/, "Must contain a special character (e.g. @, #, $)"),
  // Optional at the schema level: a referral signup inherits the referrer's
  // broker, so there is nothing to pick. Enforced in onSubmit when there is
  // no referral code.
  broker_id: z.string().optional().default(""),
  // The "Choose your admin" field. Only shown (and only required, in
  // onSubmit) while the super admin has it switched on.
  admin_id: z.string().optional().default(""),
  // Required. Operator: female clients are matched with female brokers only,
  // so it decides which list the picker shows (the server checks it too).
  gender: z.enum(["MALE", "FEMALE"], {
    errorMap: () => ({ message: "Please select Male or Female" }),
  }),
  // The code texted to the mobile. Only checked when the server asks for one.
  otp: z.string().optional().default(""),
});
type FormValues = z.infer<typeof schema>;

const GENDERS: { key: ClientGender; label: string; hint: string; Icon: React.ElementType }[] = [
  { key: "MALE", label: "Male", hint: "Male & female brokers", Icon: PiGenderMaleBold },
  { key: "FEMALE", label: "Female", hint: "Female & male brokers", Icon: PiGenderFemaleBold },
];

const PWD_RULES = [
  { id: "len",   label: "At least 8 characters",       test: (s: string) => s.length >= 8 },
  { id: "upper", label: "One uppercase letter (A–Z)",  test: (s: string) => /[A-Z]/.test(s) },
  { id: "lower", label: "One lowercase letter (a–z)",  test: (s: string) => /[a-z]/.test(s) },
  { id: "digit", label: "One number (0–9)",            test: (s: string) => /\d/.test(s) },
  { id: "spec",  label: "One special character (@, #, $…)", test: (s: string) => /[^A-Za-z0-9]/.test(s) },
];

type Strength = {
  score: number;
  label: string;
  chipClass: string;
  barClass: string;
};

function passwordStrength(pwd: string): Strength {
  const score = PWD_RULES.reduce((n, r) => n + (r.test(pwd) ? 1 : 0), 0);
  if (!pwd) {
    return { score: 0, label: "", chipClass: "", barClass: "bg-muted" };
  }
  if (score <= 2) {
    return {
      score,
      label: "Weak",
      chipClass: "bg-sell/15 text-sell ring-1 ring-sell/30",
      barClass: "bg-sell",
    };
  }
  if (score <= 4) {
    return {
      score,
      label: "Medium",
      chipClass: "bg-atm/20 text-atm ring-1 ring-atm/40",
      barClass: "bg-atm",
    };
  }
  return {
    score,
    label: "Strong",
    chipClass: "bg-buy/15 text-buy ring-1 ring-buy/30",
    barClass: "bg-buy",
  };
}

export default function RegisterPage() {
  return (
    <Suspense fallback={null}>
      <RegisterGate />
    </Suspense>
  );
}

/** On an owner's domain or referral link with sign-ups closed (client
 *  request, 23 Dec 2026) there is no form — the server would refuse it
 *  anyway — just a pointer to login. Otherwise the normal form. */
function RegisterGate() {
  const signupClosed = useSignupClosed();
  const { branding } = useBranding();
  if (!signupClosed) return <RegisterPageInner />;
  const brand = (branding?.brand_name ?? "").trim();
  return (
    <div className="space-y-4 text-center">
      <div className="mx-auto grid size-12 place-items-center rounded-full bg-muted">
        <Lock className="size-5 text-muted-foreground" />
      </div>
      <h1 className="text-lg font-semibold text-foreground">Sign-up isn&apos;t available here</h1>
      <p className="text-sm text-muted-foreground">
        {brand ? (
          <>
            Please contact <span className="font-semibold text-foreground">{brand}</span> to open your account.
          </>
        ) : (
          "Please contact your broker to open your account."
        )}
      </p>
      <Link href="/login" className="inline-block text-sm font-semibold text-mp-primary hover:text-mp-primary/80">
        Already have an account? Log in
      </Link>
    </div>
  );
}

function RegisterPageInner() {
  const router = useRouter();
  const searchParams = useSearchParams();
  // Referral code — prefilled from ?ref= but editable via the form field so a
  // user can type a friend's code (short 6-digit number or the full user_code).
  const [refCode, setRefCode] = useState(
    (searchParams?.get("ref") || "").trim().toUpperCase(),
  );
  // Demo signup mode (?demo=1 from the login "Try Demo" button): same form +
  // broker pick, but creates a PERSONAL demo account and logs in immediately.
  const demo = (searchParams?.get("demo") || "") === "1";
  const setSession = useAuthStore((s) => s.setSession);
  // On a tenant custom domain (e.g. stockcafe.live) the URL has no ?ref=,
  // so fall back to the resolved brand's admin code. Belt-and-suspenders
  // alongside the backend's Origin/Referer detection — covers the case
  // where a proxy strips the Origin header.
  const { branding } = useBranding();
  const [showPwd, setShowPwd] = useState(false);
  const [pwdFocused, setPwdFocused] = useState(false);
  const [selectedBroker, setSelectedBroker] = useState<BrokerOption | null>(null);
  const [pickerOpen, setPickerOpen] = useState(false);
  // Referral signups inherit the referrer's broker, so the picker is hidden —
  // unless the backend rejects the code and asks for an explicit pick.
  const [forcePicker, setForcePicker] = useState(false);
  // Signing up on an admin's or broker's OWN domain or referral link (client
  // decision, 22 Dec 2026: "the domain decides"). A broker's: no picker, the
  // user joins that broker. An admin's: pick one of THIS admin's brokers.
  // The server applies the same rule, so this only shapes the form.
  const signupOwnerRole = branding?.signup_owner_role ?? null;
  const ownerIsBroker = signupOwnerRole === "BROKER";
  const ownerIsAdmin = signupOwnerRole === "ADMIN";
  const ownerName = branding?.brand_name || branding?.signup_owner_code || "";
  const showBrokerPicker = !ownerIsBroker && (!refCode || forcePicker || ownerIsAdmin);

  // Does signup want a texted code? Asked of the server, not assumed: with the
  // check off nothing below renders and this page behaves exactly as before.
  const { data: signupCfg } = useQuery({
    queryKey: ["auth", "signup-config"],
    queryFn: () => AuthAPI.signupConfig(),
    // Always re-asked when the form opens. The query cache is kept in
    // localStorage, so a longer fresh window let a reload keep an old answer —
    // the super admin switched "Choose your admin" on and the form still hid
    // it for minutes. The saved answer still paints first; this corrects it.
    staleTime: 0,
    retry: false,
  });
  // The saved query cache (localStorage) is only there in the browser, so the
  // server always draws the form without these fields. Reading the saved
  // answer on the browser's FIRST draw made the two differ (hydration error:
  // "Choose your broker" vs "Choose your admin"). Use it from the next draw.
  const [mounted, setMounted] = useState(false);
  useEffect(() => setMounted(true), []);
  const needOtp = mounted && !!signupCfg?.sms_otp;
  // "Choose your admin": shown only when the super admin has switched it on,
  // and only where the broker picker is (a referral places the user itself).
  // Never on an admin's or broker's own domain or link: the owner already
  // decides the admin.
  const adminPicker =
    mounted && !!signupCfg?.admin_picker && showBrokerPicker && !signupOwnerRole;
  const [selectedAdmin, setSelectedAdmin] = useState<SignupAdminOption | null>(null);
  const [otpSentTo, setOtpSentTo] = useState<string | null>(null);
  const [otpSending, setOtpSending] = useState(false);
  const [cooldown, setCooldown] = useState(0);
  useEffect(() => {
    if (cooldown <= 0) return;
    const t = setTimeout(() => setCooldown((c) => c - 1), 1000);
    return () => clearTimeout(t);
  }, [cooldown]);

  const form = useForm<FormValues>({
    resolver: zodResolver(schema),
    // Prefilled when arriving from the /start landing page's thank-you screen,
    // so the visitor does not type the name and number they just gave us.
    defaultValues: {
      full_name: (searchParams?.get("name") || "").trim().slice(0, 80),
      email: "",
      mobile: (searchParams?.get("mobile") || "").replace(/\D/g, "").slice(-10),
      password: "",
      broker_id: "",
      admin_id: "",
      otp: "",
    },
    mode: "onChange",
  });
  const brokerId = form.watch("broker_id");
  const mobileVal = form.watch("mobile") || "";
  // A code belongs to the number it was sent to. Change the number and the
  // code in the box is for someone else, so the box goes away.
  const codeIsForThisNumber = otpSentTo !== null && otpSentTo === mobileVal;
  useEffect(() => {
    if (otpSentTo !== null && otpSentTo !== mobileVal) form.setValue("otp", "");
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [mobileVal, otpSentTo]);

  async function sendCode() {
    if (!/^[6-9]\d{9}$/.test(mobileVal)) {
      form.setError("mobile", { message: "Enter a valid 10-digit mobile first" });
      return;
    }
    setOtpSending(true);
    try {
      const r = await AuthAPI.requestSignupOtp(mobileVal, form.getValues("full_name"));
      setOtpSentTo(mobileVal);
      setCooldown(60);
      toast.success(r?.message || "Verification code sent");
    } catch (err) {
      toast.error(err instanceof ApiError ? err.message : "Could not send the code");
    } finally {
      setOtpSending(false);
    }
  }

  const pwd = form.watch("password") || "";
  const strength = passwordStrength(pwd);
  // All five rules met and the field left alone → the checklist has nothing
  // left to teach, so it folds away instead of pushing the form down a screen.
  const showRules =
    pwdFocused || (pwd.length > 0 && !PWD_RULES.every((r) => r.test(pwd)));

  async function onSubmit(values: FormValues) {
    // Broker is REQUIRED (unless a referral link already places the user under
    // its referrer's broker). Block submit until one is picked.
    // With "Choose your admin" on, the user picks EITHER an admin (joins
    // directly under them) OR a broker — one of the two is required.
    if (adminPicker && !refCode && !values.admin_id && !values.broker_id) {
      form.setError("admin_id", { message: "Choose an admin or a broker below" });
      return;
    }
    // On a broker's own domain/link no broker is picked; on an admin's one
    // is, even though the link carries a code.
    const needBroker = ownerIsAdmin || (!refCode && !ownerIsBroker);
    if (!adminPicker && needBroker && !values.broker_id) {
      form.setError("broker_id", { message: "Please choose your broker" });
      return;
    }
    if (needOtp) {
      if (!codeIsForThisNumber) {
        form.setError("otp", { message: "Send a verification code to this mobile first" });
        return;
      }
      if (!/^\d{5}$/.test(values.otp || "")) {
        form.setError("otp", { message: "Enter the 5-digit code from the SMS" });
        return;
      }
    }
    try {
      const body = {
        full_name: values.full_name,
        email: values.email,
        mobile: values.mobile,
        password: values.password,
        // Only one of the two is sent while the admin field is on.
        broker_id:
          ownerIsBroker || (adminPicker && values.admin_id) ? undefined : values.broker_id,
        admin_id: adminPicker && values.admin_id ? values.admin_id : undefined,
        gender: values.gender,
        otp: needOtp ? values.otp : undefined,
        referral_code: refCode || branding?.signup_owner_code || branding?.user_code || undefined,
      };
      // Signing up opens a DEMO account and logs straight in — nobody becomes
      // a real client of the book by filling a form. They try the platform on
      // virtual money and turn real deliberately, from Profile → Switch to
      // Real Account, which is the moment their admin is told.
      //
      // The server enforces this on both routes, so the only difference left
      // between them is which one an older build happens to call.
      const pair = demo
        ? await AuthAPI.demoRegister(body)
        : await AuthAPI.register(body);
      setSession(pair as any);
      toast.success("Demo account ready — 🪙10,00,000 virtual balance");
      router.push("/dashboard");
      return;
    } catch (err) {
      const msg = err instanceof ApiError ? err.message : "Registration failed";
      // A referral link hides the picker. If the code turned out not to resolve
      // to a referrer, the backend asks for a broker — reveal the picker so the
      // user isn't stuck on an error they can't act on.
      if (msg.toLowerCase().includes("broker") || msg.toLowerCase().includes("admin")) setForcePicker(true);
      toast.error(msg);
    }
  }

  const gender = form.watch("gender") as ClientGender | undefined;
  const tone = gender ? GENDER_TONE[gender] : null;
  function pickGender(g: ClientGender) {
    form.setValue("gender", g, { shouldValidate: true });
  }
  // Admin and broker are either/or (client, 4 Dec): picking an admin clears
  // any broker — the user joins directly under the admin.
  function pickAdmin(a: SignupAdminOption | null) {
    setSelectedAdmin(a);
    form.setValue("admin_id", a?.id ?? "");
    if (a) form.clearErrors("admin_id");
    form.setValue("broker_id", "");
    setSelectedBroker(null);
    setPickerOpen(false);
  }
  function clearBroker() {
    form.setValue("broker_id", "");
    setSelectedBroker(null);
    setPickerOpen(false);
  }

  return (
    <div className="space-y-4 sm:space-y-6">
      {/* Header — hidden on mobile (tab bar already says "Register"),
          visible on desktop where the tab bar is absent. */}
      <div className="hidden space-y-1.5 lg:block">
        <h2 className="text-3xl font-bold tracking-tight">
          {demo ? "Create demo account" : "Create account"}
        </h2>
        <p className="text-sm text-muted-foreground">
          {demo
            ? "Practice with 🪙10,00,000 virtual money — switch to a real account anytime."
            : "Open your trading account in 60 seconds."}
        </p>
      </div>

      {/* Demo banner — always visible (mobile too) so the user knows this signup
          is a risk-free practice account. */}
      {demo && (
        <div className="flex items-start gap-2 rounded-xl border border-primary/40 bg-primary/5 px-3 py-2.5">
          <span className="text-base leading-none">🪙</span>
          <span className="text-[11px] leading-snug text-muted-foreground">
            <span className="font-bold text-foreground">Demo account</span> — pre-funded with{" "}
            <span className="font-bold text-foreground">🪙10,00,000</span> virtual balance. No real
            money. You can convert it to a real account anytime from your profile.
          </span>
        </div>
      )}

      {/* Form */}
      <form onSubmit={form.handleSubmit(onSubmit)} className="space-y-3.5 sm:space-y-5">
        {/* Full name */}
        <div className="space-y-1.5">
          <Label htmlFor="full_name" className="text-sm font-semibold text-foreground">Full name</Label>
          <div className="relative">
            <User className="absolute left-3.5 top-1/2 size-4 -translate-y-1/2 text-muted-foreground" />
            <Input
              id="full_name"
              placeholder="Rohan Sharma"
              autoComplete="name"
              className="h-10 rounded-xl border-border/60 bg-muted/40 pl-10 text-sm transition-colors focus:border-primary/50 focus:bg-background sm:h-12"
              {...form.register("full_name")}
            />
          </div>
          {form.formState.errors.full_name && (
            <p className="text-xs text-destructive">{form.formState.errors.full_name.message}</p>
          )}
        </div>

        {/* Email + Mobile */}
        <div className="grid grid-cols-2 gap-3 sm:gap-4">
          <div className="space-y-1.5">
            <Label htmlFor="email" className="text-sm font-semibold text-foreground">Email</Label>
            <div className="relative">
              <Mail className="absolute left-3 top-1/2 size-3.5 -translate-y-1/2 text-muted-foreground sm:left-3.5 sm:size-4" />
              <Input
                id="email"
                type="email"
                placeholder="you@example.com"
                autoComplete="email"
                className="h-10 rounded-xl border-border/60 bg-muted/40 pl-9 text-sm transition-colors focus:border-primary/50 focus:bg-background sm:h-12 sm:pl-10"
                {...form.register("email")}
              />
            </div>
            {form.formState.errors.email && (
              <p className="text-xs text-destructive">{form.formState.errors.email.message}</p>
            )}
          </div>
          <div className="space-y-1.5">
            <Label htmlFor="mobile" className="text-sm font-semibold text-foreground">Mobile</Label>
            <div className="relative">
              <Phone className="absolute left-3 top-1/2 size-3.5 -translate-y-1/2 text-muted-foreground sm:left-3.5 sm:size-4" />
              <Input
                id="mobile"
                inputMode="numeric"
                maxLength={10}
                autoComplete="tel"
                placeholder="9999900000"
                className="h-10 rounded-xl border-border/60 bg-muted/40 pl-9 text-sm transition-colors focus:border-primary/50 focus:bg-background sm:h-12 sm:pl-10"
                {...form.register("mobile")}
              />
            </div>
            {form.formState.errors.mobile && (
              <p className="text-xs text-destructive">{form.formState.errors.mobile.message}</p>
            )}
          </div>
        </div>

        {/* Mobile verification — only when the server asks for it. */}
        {needOtp && (
          <div className="space-y-2 rounded-xl border border-primary/25 bg-primary/5 p-3">
            <div className="flex items-center justify-between gap-2">
              <div className="flex items-center gap-2 text-xs font-semibold text-foreground">
                <ShieldCheck className="size-4 text-primary" />
                Verify your mobile
              </div>
              <Button
                type="button"
                size="sm"
                variant="outline"
                onClick={sendCode}
                disabled={otpSending || cooldown > 0 || !/^[6-9]\d{9}$/.test(mobileVal)}
                className="h-8 shrink-0 rounded-lg px-3 text-xs"
              >
                {otpSending
                  ? "Sending…"
                  : cooldown > 0
                    ? `Resend in ${cooldown}s`
                    : codeIsForThisNumber
                      ? "Resend code"
                      : "Send code"}
              </Button>
            </div>
            {codeIsForThisNumber ? (
              <>
                <Input
                  id="otp"
                  inputMode="numeric"
                  autoComplete="one-time-code"
                  maxLength={5}
                  placeholder="5-digit code"
                  className="h-10 rounded-xl border-border/60 bg-background text-center text-base tracking-[0.4em]"
                  {...form.register("otp")}
                />
                <p className="text-[11px] text-muted-foreground">
                  Sent by SMS to {mobileVal.slice(0, 2)}******{mobileVal.slice(-2)}. It is valid for 5 minutes.
                </p>
              </>
            ) : (
              <p className="text-[11px] text-muted-foreground">
                We will text a 5-digit code to the mobile above. Enter it here to continue.
              </p>
            )}
            {form.formState.errors.otp && (
              <p className="text-xs text-destructive">{form.formState.errors.otp.message}</p>
            )}
          </div>
        )}

        {/* Password */}
        <div className="space-y-1.5">
          <div className="flex items-center justify-between">
            <Label htmlFor="password" className="text-sm font-semibold text-foreground">Password</Label>
            {pwd && (
              <span
                className={cn(
                  "rounded-full px-2.5 py-0.5 text-[10px] font-bold uppercase tracking-wider",
                  strength.chipClass,
                )}
              >
                {strength.label}
              </span>
            )}
          </div>

          <div className="relative">
            <Lock className="absolute left-3.5 top-1/2 size-4 -translate-y-1/2 text-muted-foreground" />
            <Input
              id="password"
              type={showPwd ? "text" : "password"}
              placeholder="e.g. Abc@1234"
              autoComplete="new-password"
              className="h-10 rounded-xl border-border/60 bg-muted/40 pl-10 pr-12 text-sm transition-colors focus:border-primary/50 focus:bg-background sm:h-12"
              {...form.register("password", {
                onBlur: () => setPwdFocused(false),
              })}
              onFocus={() => setPwdFocused(true)}
            />
            <button
              type="button"
              onClick={() => setShowPwd((v) => !v)}
              aria-label={showPwd ? "Hide password" : "Show password"}
              aria-pressed={showPwd}
              tabIndex={-1}
              className="absolute inset-y-0 right-0 flex items-center px-3.5 text-muted-foreground transition-colors hover:text-foreground"
            >
              {showPwd ? <EyeOff className="size-4" /> : <Eye className="size-4" />}
            </button>
          </div>

          {/* Strength bar */}
          <div className="flex gap-1.5" aria-hidden>
            {[0, 1, 2, 3, 4].map((i) => (
              <div
                key={i}
                className={cn(
                  "h-1 flex-1 rounded-full transition-colors duration-300 sm:h-1.5",
                  i < strength.score ? strength.barClass : "bg-muted",
                )}
              />
            ))}
          </div>

          {/* Live rules checklist — always 2-col so it stays compact on mobile */}
          {showRules && (
            <ul
              className="grid grid-cols-2 gap-1.5 rounded-xl border border-border/40 bg-muted/20 p-3 sm:gap-2 sm:p-3.5"
              aria-live="polite"
            >
              {PWD_RULES.map((r) => {
                const ok = r.test(pwd);
                return (
                  <li
                    key={r.id}
                    className={cn(
                      "flex items-center gap-1.5 text-[11px] transition-colors sm:text-xs",
                      ok ? "text-buy" : "text-muted-foreground",
                    )}
                  >
                    <span
                      className={cn(
                        "grid size-3.5 shrink-0 place-items-center rounded-full transition-colors sm:size-4",
                        ok ? "bg-buy/15" : "bg-muted",
                      )}
                    >
                      {ok ? (
                        <Check className="size-2 sm:size-2.5" strokeWidth={3} />
                      ) : (
                        <X className="size-2 text-muted-foreground sm:size-2.5" strokeWidth={3} />
                      )}
                    </span>
                    <span className="leading-tight">{r.label}</span>
                  </li>
                );
              })}
            </ul>
          )}

          {form.formState.errors.password && !showRules && (
            <p className="text-xs text-destructive">{form.formState.errors.password.message}</p>
          )}
        </div>

        {/* Referral code — optional. Prefilled from the ?ref= link but editable
            so a user can type a friend's 6-digit code (or full user code). */}
        <div className="space-y-1.5">
          <Label htmlFor="ref" className="text-sm font-semibold text-foreground">
            Referral code <span className="font-normal text-muted-foreground">(optional)</span>
          </Label>
          <div className="relative">
            <Gift className="absolute left-3.5 top-1/2 size-4 -translate-y-1/2 text-muted-foreground" />
            <Input
              id="ref"
              inputMode="text"
              placeholder="e.g. 048213"
              value={refCode}
              onChange={(e) => setRefCode(e.target.value.trim().toUpperCase())}
              className="h-10 rounded-xl border-border/60 bg-muted/40 pl-10 text-sm transition-colors focus:border-primary/50 focus:bg-background sm:h-12"
            />
          </div>
          <p className="text-[11px] text-muted-foreground">
            Have a friend&apos;s code? Enter it to join under them and reward them.
          </p>
        </div>

        {/* Gender — asked before the broker: it picks which list opens
            first (both are a tap apart) and the app colour. */}
        <div className="space-y-1.5">
          <Label className="text-sm font-semibold text-foreground">I am</Label>
          <div className="grid grid-cols-2 gap-2.5">
            {GENDERS.map(({ key, label, hint, Icon }) => {
              const on = gender === key;
              const f = key === "FEMALE";
              return (
                <button
                  type="button"
                  key={key}
                  aria-pressed={on}
                  onClick={() => pickGender(key)}
                  className={cn(
                    "relative flex items-center gap-2.5 rounded-xl border-2 px-3 py-2.5 text-left transition-all active:scale-[0.98]",
                    on
                      ? f
                        ? "border-pink-500 bg-pink-500/10 shadow-md shadow-pink-500/15"
                        : "border-sky-500 bg-sky-500/10 shadow-md shadow-sky-500/15"
                      : "border-border/60 bg-muted/30 hover:border-foreground/25",
                  )}
                >
                  <span
                    className={cn(
                      "grid size-9 shrink-0 place-items-center rounded-full transition-colors",
                      on
                        ? f
                          ? "bg-pink-500 text-white"
                          : "bg-sky-500 text-white"
                        : f
                          ? "bg-pink-500/10 text-pink-600 dark:text-pink-400"
                          : "bg-sky-500/10 text-sky-600 dark:text-sky-400",
                    )}
                  >
                    <Icon className="size-5" />
                  </span>
                  <span className="min-w-0">
                    <span className="block text-sm font-bold">{label}</span>
                    <span className="block text-[10.5px] leading-tight text-muted-foreground">{hint}</span>
                  </span>
                  {on && (
                    <Check
                      className={cn("absolute right-2 top-2 size-3.5", f ? "text-pink-500" : "text-sky-500")}
                      strokeWidth={3}
                    />
                  )}
                </button>
              );
            })}
          </div>
          {form.formState.errors.gender && (
            <p className="text-xs text-destructive">{form.formState.errors.gender.message}</p>
          )}
        </div>

        {/* Broker selection — browse all, or search by city or PIN code, and
            pick who you join under. Skipped
            on a referral link: the referrer's own broker/admin chain is
            inherited, so the new user lands in the referrer's pool. */}
        {!showBrokerPicker ? (
          <div className="flex items-start gap-2 rounded-xl border border-primary/40 bg-primary/5 px-3 py-2.5">
            <Building2 className="mt-0.5 size-3.5 shrink-0 text-primary" />
            {ownerIsBroker ? (
              <span className="text-[11px] leading-snug text-muted-foreground">
                You&apos;re joining{" "}
                <span className="font-bold text-foreground">{ownerName || "this broker"}</span> — you&apos;ll be
                placed under this broker.
              </span>
            ) : (
              <span className="text-[11px] leading-snug text-muted-foreground">
                Joining via referral <span className="font-mono font-bold text-foreground">{refCode}</span> — you&apos;ll be
                placed under the same broker as the person who referred you.
              </span>
            )}
          </div>
        ) : (
        <>
        {adminPicker && (
          <div className="space-y-1.5">
            <Label className="text-sm font-semibold text-foreground">Choose your admin</Label>
            {selectedBroker ? (
              <div className="flex items-center justify-between gap-2 rounded-xl border border-dashed border-border px-3 py-3 text-xs text-muted-foreground opacity-70">
                <span className="flex items-center gap-2">
                  <UserCog className="size-4 shrink-0" />
                  You chose a broker below — clear it to join an admin directly instead.
                </span>
                <button
                  type="button"
                  onClick={clearBroker}
                  className="shrink-0 font-bold text-primary hover:opacity-80"
                >
                  Clear
                </button>
              </div>
            ) : (
              <AdminChooser value={selectedAdmin} onChange={pickAdmin} />
            )}
            {form.formState.errors.admin_id && (
              <p className="text-xs text-destructive">{form.formState.errors.admin_id.message}</p>
            )}
          </div>
        )}
        <div className="space-y-1.5">
          <Label className="text-sm font-semibold text-foreground">
            {adminPicker ? "Or choose your broker" : "Choose your broker"}
          </Label>
          {adminPicker && selectedAdmin ? (
            <div className="flex items-center justify-between gap-2 rounded-xl border border-dashed border-border px-3 py-3 text-xs text-muted-foreground opacity-70">
              <span className="flex items-center gap-2">
                <Building2 className="size-4 shrink-0" />
                <span>
                  You&apos;ll join directly under{" "}
                  <span className="font-bold text-foreground">
                    {selectedAdmin.full_name || selectedAdmin.user_code}
                  </span>{" "}
                  — no broker needed.
                </span>
              </span>
              <button
                type="button"
                onClick={() => pickAdmin(null)}
                className="shrink-0 font-bold text-primary hover:opacity-80"
              >
                Clear
              </button>
            </div>
          ) : !gender ? (
            <div className="flex items-center gap-2.5 rounded-xl border border-dashed border-border px-3 py-4 text-xs text-muted-foreground">
              <span className="flex shrink-0 -space-x-1.5">
                <span className="grid size-7 place-items-center rounded-full bg-sky-500/15 text-sky-600 ring-2 ring-background dark:text-sky-400">
                  <PiGenderMaleBold className="size-3.5" />
                </span>
                <span className="grid size-7 place-items-center rounded-full bg-pink-500/15 text-pink-600 ring-2 ring-background dark:text-pink-400">
                  <PiGenderFemaleBold className="size-3.5" />
                </span>
              </span>
              Select Male or Female above to see your brokers.
            </div>
          ) : selectedBroker && !pickerOpen ? (
            <div
              className={cn(
                "flex items-center justify-between gap-2 rounded-xl border px-3 py-2.5",
                tone?.picked,
              )}
            >
              <span className="min-w-0">
                <span className="flex items-center gap-1.5 text-sm font-bold">
                  <Building2 className={cn("size-3.5 shrink-0", tone?.icon)} />
                  {brokerTitle(selectedBroker)}
                </span>
                <span className="mt-0.5 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-[11px] text-muted-foreground">
                  {selectedBroker.city && (
                    <span className="inline-flex items-center gap-0.5"><MapPin className="size-3" /> {selectedBroker.city}</span>
                  )}
                  {selectedBroker.pincode && (
                    <span className="font-mono">{selectedBroker.pincode}</span>
                  )}
                  <span className="font-mono">{selectedBroker.user_code}</span>
                </span>
              </span>
              <button
                type="button"
                onClick={() => setPickerOpen(true)}
                className={cn("shrink-0 text-xs font-bold hover:opacity-80", tone?.text)}
              >
                Change
              </button>
            </div>
          ) : (
            <BrokerPicker
              key={gender}
              gender={gender}
              value={brokerId || null}
              // On an admin's own domain or link: only that admin's brokers.
              adminId={ownerIsAdmin ? branding?.signup_owner_id ?? null : null}
              onSelect={(b) => {
                form.setValue("broker_id", b.id, { shouldValidate: true });
                form.clearErrors("admin_id");
                setSelectedBroker(b);
                setPickerOpen(false);
              }}
            />
          )}
          {form.formState.errors.broker_id && (
            <p className="text-xs text-destructive">{form.formState.errors.broker_id.message}</p>
          )}
        </div>
        </>
        )}

        <Button
          type="submit"
          className="h-10 w-full rounded-xl border-0 bg-[#141714] text-sm font-semibold text-white transition-colors hover:bg-[#2C312C] dark:bg-mp-primary dark:hover:bg-mp-primary/90 sm:h-12"
          loading={form.formState.isSubmitting}
        >
          {demo ? "Start demo — 🪙10,00,000 free" : "Create account"}
        </Button>
      </form>

      {/* Footer */}
      <p className="text-center text-sm text-muted-foreground">
        Already have an account?{" "}
        <Link href="/login" className="font-semibold text-mp-primary hover:text-mp-primary/80">
          Sign in
        </Link>
      </p>
    </div>
  );
}

/* "Choose your admin" — the super admin switches this field on in Platform
   settings and picks which admins it offers. Picking one narrows the broker
   list below to that admin's brokers. */
function AdminChooser({
  value,
  onChange,
}: {
  value: SignupAdminOption | null;
  onChange: (a: SignupAdminOption | null) => void;
}) {
  const [q, setQ] = useState("");
  const { data, isLoading, isError, refetch } = useQuery({
    queryKey: ["auth", "signup-admins"],
    queryFn: () => AuthAPI.signupAdmins(),
    // Re-asked on every open for the same reason as signup-config: an admin
    // the super admin just hid must not stay pickable from a saved list.
    staleTime: 0,
    retry: false,
  });

  if (value) {
    return (
      <div className="flex items-center justify-between gap-2 rounded-xl border border-primary bg-primary/10 px-3 py-2.5">
        <span className="min-w-0">
          <span className="flex items-center gap-1.5 text-sm font-bold">
            <UserCog className="size-3.5 shrink-0 text-primary" />
            <span className="truncate">{value.full_name || value.user_code}</span>
          </span>
          <span className="mt-0.5 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-[11px] text-muted-foreground">
            {value.city && (
              <span className="inline-flex items-center gap-0.5"><MapPin className="size-3" /> {value.city}</span>
            )}
            <span className="font-mono">{value.user_code}</span>
          </span>
        </span>
        <button
          type="button"
          onClick={() => onChange(null)}
          className="shrink-0 text-xs font-bold text-primary hover:opacity-80"
        >
          Change
        </button>
      </div>
    );
  }

  const needle = q.trim().toLowerCase();
  const admins = (data || []).filter(
    (a) =>
      !needle ||
      (a.full_name || "").toLowerCase().includes(needle) ||
      a.user_code.toLowerCase().includes(needle) ||
      (a.city || "").toLowerCase().includes(needle),
  );

  return (
    <div className="space-y-2 rounded-xl border border-border/60 p-2">
      <div className="relative">
        <Search className="pointer-events-none absolute left-2.5 top-1/2 size-4 -translate-y-1/2 text-muted-foreground" />
        <Input
          value={q}
          onChange={(e) => setQ(e.target.value)}
          placeholder="Search admin by name, code or city"
          className="h-9 pl-8"
        />
      </div>
      <div className="max-h-56 space-y-1 overflow-y-auto">
        {isLoading ? (
          <div className="py-4 text-center text-xs text-muted-foreground">Loading admins…</div>
        ) : isError ? (
          <div className="py-4 text-center text-xs text-muted-foreground">
            Could not load admins.{" "}
            <button type="button" onClick={() => refetch()} className="font-bold text-primary hover:opacity-80">
              Try again
            </button>
          </div>
        ) : admins.length === 0 ? (
          <div className="py-4 text-center text-xs text-muted-foreground">No admins found.</div>
        ) : (
          admins.map((a) => (
            <button
              type="button"
              key={a.id}
              onClick={() => onChange(a)}
              className="flex w-full items-center justify-between gap-2 rounded-lg border border-transparent px-3 py-2.5 text-left transition-colors hover:bg-muted/50"
            >
              <span className="flex min-w-0 items-center gap-1.5">
                <UserCog className="size-3.5 shrink-0 text-primary" />
                <span className="truncate text-sm font-bold">{a.full_name || a.user_code}</span>
                {a.city && (
                  <span className="inline-flex shrink-0 items-center gap-0.5 rounded-md bg-muted px-1.5 py-0.5 text-[10.5px] font-semibold text-foreground/80">
                    <MapPin className="size-3" /> {a.city}
                  </span>
                )}
              </span>
              <span className="shrink-0 font-mono text-[11px] text-muted-foreground">{a.user_code}</span>
            </button>
          ))
        )}
      </div>
    </div>
  );
}
