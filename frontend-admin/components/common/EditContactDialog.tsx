"use client";

import { useEffect, useState } from "react";
import { toast } from "sonner";
import { AtSign } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";

/**
 * Change an account's email and/or mobile (client request, 23 Dec 2026).
 * Used for users, brokers and admins — by whoever manages them — and for
 * one's own profile. Only changed fields are sent; the server validates
 * them, refuses duplicates within the account's role and audit-logs it.
 *
 * Both are login IDs, so the dialog says so: the person logs in with the
 * new email / mobile from now on.
 */
export function EditContactDialog({
  open,
  onOpenChange,
  title,
  email,
  mobile,
  onSave,
  onSaved,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  title: string;
  email: string | null | undefined;
  mobile: string | null | undefined;
  /** Send `{ email?, mobile? }` (only what changed). */
  onSave: (body: { email?: string; mobile?: string }) => Promise<unknown>;
  onSaved?: () => void;
}) {
  const [e, setE] = useState(email ?? "");
  const [m, setM] = useState(mobile ?? "");
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    if (open) {
      setE(email ?? "");
      setM(mobile ?? "");
    }
  }, [open, email, mobile]);

  const body: { email?: string; mobile?: string } = {};
  if (e.trim() && e.trim().toLowerCase() !== (email ?? "").toLowerCase()) body.email = e.trim();
  if (m.trim() && m.trim() !== (mobile ?? "")) body.mobile = m.trim();
  const nothingChanged = !body.email && !body.mobile;

  async function save() {
    if (nothingChanged) return;
    setSaving(true);
    try {
      await onSave(body);
      toast.success("Contact details updated");
      onOpenChange(false);
      onSaved?.();
    } catch (err: any) {
      toast.error(err?.message || "Could not update contact details");
    } finally {
      setSaving(false);
    }
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-sm">
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2">
            <AtSign className="size-4" /> {title}
          </DialogTitle>
          <DialogDescription>
            Email and mobile are both used to log in — the new ones work from the next login.
          </DialogDescription>
        </DialogHeader>
        <div className="space-y-3">
          <div className="space-y-1.5">
            <Label htmlFor="contact-email">Email</Label>
            <Input
              id="contact-email"
              type="email"
              autoComplete="off"
              value={e}
              onChange={(ev) => setE(ev.target.value)}
              placeholder="name@example.com"
            />
          </div>
          <div className="space-y-1.5">
            <Label htmlFor="contact-mobile">Mobile</Label>
            <Input
              id="contact-mobile"
              inputMode="numeric"
              autoComplete="off"
              value={m}
              onChange={(ev) => setM(ev.target.value.replace(/[^\d+]/g, "").slice(0, 13))}
              placeholder="10-digit mobile"
            />
          </div>
        </div>
        <DialogFooter className="gap-2 pt-1">
          <Button variant="outline" onClick={() => onOpenChange(false)} disabled={saving}>
            Cancel
          </Button>
          <Button onClick={save} loading={saving} disabled={nothingChanged}>
            Save
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
