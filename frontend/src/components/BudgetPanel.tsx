"use client";

import React, { useEffect, useMemo, useState } from "react";
import { CategoryDonutSvgChart } from "@/components/MiniCharts";
import {
  Plus,
  Trash2,
  CheckCircle2,
  Circle,
  Camera,
  ImagePlus,
  Users,
  Pencil,
  Check,
  X,
  Receipt,
  ArrowRight,
  ArrowLeftRight,
  Share2,
} from "lucide-react";
import {
  api,
  ApiError,
  BudgetSummary,
  Expense,
  fullAssetUrl,
  ReceiptPhoto,
  TripDay,
  TripFxInfo,
} from "@/lib/api";
import type { PendingOfflineExpense, PendingOfflineReceipt } from "@/lib/idbStore";
import { compressReceiptImage, shareReceiptFilesToAgent } from "@/lib/imageCompress";
import { AppLang, tr, useAppLang } from "@/lib/i18n";

export interface OfflineExpenseDraftInput {
  title: string;
  category: string;
  day_number: number | null;
  amount: number;
  currency: string;
  paid_by: string;
  split_between: string[];
  is_booked: boolean;
  notes: string;
}

interface Props {
  tripId: number;
  days: TripDay[];
  expenses: Expense[];
  receipts: ReceiptPhoto[];
  summary: BudgetSummary | null;
  fxInfo?: TripFxInfo | null;
  members: string[];
  activeDayNumber: number | null;
  enableGroupSplit?: boolean;
  enableReceiptInbox?: boolean;
  isOffline?: boolean;
  isSnapshotMode?: boolean;
  pendingOfflineExpenses?: PendingOfflineExpense[];
  pendingOfflineReceipts?: Array<PendingOfflineReceipt & { objectUrl: string }>;
  onLocalAddExpense?: (payload: OfflineExpenseDraftInput) => Promise<void>;
  onLocalDeleteOfflineExpense?: (clientId: string) => Promise<void>;
  onLocalQueueReceipt?: (
    file: File,
    opts: { day_number?: number | null; uploaded_by?: string; note?: string; alreadyCompressed?: boolean }
  ) => Promise<void>;
  onLocalDeleteOfflineReceipt?: (clientId: string) => Promise<void>;
  onRefresh: () => Promise<void>;
}

const CAT_LABELS_ZH: Record<string, string> = {
  hotel: "酒店住宿",
  flight: "机票航班",
  transit: "当地交通",
  ticket: "景点门票",
  food: "餐饮美食",
  shopping: "购物补给",
  other: "其他杂项",
};

const CAT_LABELS_EN: Record<string, string> = {
  hotel: "Hotels",
  flight: "Flights",
  transit: "Transit",
  ticket: "Tickets",
  food: "Dining",
  shopping: "Shopping",
  other: "Other",
};

const FALLBACK_CURRENCIES = ["USD", "EUR", "GBP", "JPY", "CNY", "HKD", "TWD", "SGD", "KRW", "THB"];
const CUSTOM_CURRENCY_SENTINEL = "__CUSTOM__";

type RateMode = "per10000" | "per100" | "per1" | "inverse";

function defaultRateMode(foreignCurr: string): RateMode {
  if (foreignCurr === "VND" || foreignCurr === "IDR") return "per10000";
  if (foreignCurr === "JPY" || foreignCurr === "KRW" || foreignCurr === "ISK" || foreignCurr === "HUF") {
    return "per100";
  }
  return "per1";
}

function formatRateFromPer1(ratePer1: number, mode: RateMode): string {
  if (!ratePer1 || ratePer1 <= 0) return "";
  if (mode === "per10000") return String(Math.round(ratePer1 * 10000 * 1000) / 1000);
  if (mode === "per100") return String(Math.round(ratePer1 * 100 * 1000) / 1000);
  if (mode === "inverse") return String(Math.round((1 / ratePer1) * 1000) / 1000);
  return String(Math.round(ratePer1 * 10000) / 10000);
}

function toRatePer1(rawVal: string, mode: RateMode): number | null {
  const v = Number(rawVal);
  if (!rawVal.trim() || Number.isNaN(v) || v <= 0) return null;
  if (mode === "per10000") return v / 10000;
  if (mode === "per100") return v / 100;
  if (mode === "inverse") return 1 / v;
  return v;
}

function formatCurrencyMap(map: Record<string, number> | undefined, baseCurr: string): string {
  if (!map) return `0 ${baseCurr}`;
  const entries = Object.entries(map).filter(([, v]) => Math.abs(v) > 0.001);
  if (entries.length === 0) return `0 ${baseCurr}`;
  return entries
    .map(([c, v]) => `${v.toLocaleString(undefined, { maximumFractionDigits: 2 })} ${c}`)
    .join(" + ");
}

interface DualFxProps {
  amountStr: string;
  foreignCurr: string;
  baseCurr: string;
  rateMode: RateMode;
  rateVal: string;
  convertedBaseVal: string;
  liveRatePer1?: number;
  onChangeMode: (nextMode: RateMode) => void;
  onChangeRateVal: (nextRateVal: string) => void;
  onChangeConvertedBaseVal: (nextBaseVal: string) => void;
  onApplyLiveRate: () => void;
}

function DualCurrencyConverter({
  amountStr,
  foreignCurr,
  baseCurr,
  rateMode,
  rateVal,
  convertedBaseVal,
  liveRatePer1,
  onChangeMode,
  onChangeRateVal,
  onChangeConvertedBaseVal,
  onApplyLiveRate,
}: DualFxProps) {
  const lang = useAppLang();
  const t = (en: string, zh: string) => tr(lang, en, zh);
  return (
    <div className="space-y-2 rounded-xl border border-[#EAE1D3] bg-white p-3 text-xs">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="inline-flex items-center gap-1 font-semibold text-[#5C4D40]">
          <ArrowLeftRight className="h-3.5 w-3.5 text-[#2F6F5E]" />
          {t(
            `Two-way FX converter (leave blank to log in ${foreignCurr})`,
            `双向汇率折算（不填则按 ${foreignCurr} 原币种记账）`
          )}
        </span>
        {liveRatePer1 && liveRatePer1 > 0 && (
          <button
            type="button"
            onClick={onApplyLiveRate}
            className="rounded-lg border border-[#E8DFD1] bg-[#FBF8F3] px-2 py-0.5 text-[11px] font-semibold text-[#2F6F5E] hover:bg-[#EBF5F0] cursor-pointer"
          >
            {t("Use today's rate", "填入今日参考汇率")}
          </button>
        )}
      </div>

      <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
        {/* Left: Flexible Rate Direction (100 foreign / 1 foreign / 1 base) */}
        <div className="flex items-center gap-1.5 rounded-lg border border-[#EFE7DB] bg-[#FBF8F3] px-2 py-1.5">
          <select
            value={rateMode}
            onChange={(e) => onChangeMode(e.target.value as RateMode)}
            className="shrink-0 whitespace-nowrap rounded bg-white border border-[#E8DFD1] px-1.5 py-0.5 text-[11px] font-semibold text-[#2C2621] cursor-pointer"
          >
            {(foreignCurr === "VND" || foreignCurr === "IDR") && (
              <option value="per10000">{lang === "zh" ? `1万 ${foreignCurr} =` : `10k ${foreignCurr} =`}</option>
            )}
            <option value="per100">100 {foreignCurr} =</option>
            <option value="per1">1 {foreignCurr} =</option>
            <option value="inverse">1 {baseCurr} =</option>
          </select>
          <input
            type="number"
            step="0.0001"
            min="0"
            placeholder={
              rateMode === "per10000"
                ? t("e.g. 0.40", "如 2.85")
                : rateMode === "per100"
                ? t("e.g. 0.65", "如 4.65")
                : rateMode === "inverse"
                ? t("e.g. 150", "如 21.5")
                : t("e.g. 0.0065", "如 0.0465")
            }
            value={rateVal}
            onChange={(e) => onChangeRateVal(e.target.value)}
            className="w-full min-w-0 bg-transparent text-xs font-semibold tabular-nums text-[#2C2621] focus:outline-none"
          />
          <span className="shrink-0 text-[11px] font-medium text-[#786D62]">
            {rateMode === "inverse" ? foreignCurr : baseCurr}
          </span>
        </div>

        {/* Right: Direct Editable Paid Base Amount (Reverse-calculates rate!) */}
        <div className="flex items-center gap-1.5 rounded-lg border border-[#EFE7DB] bg-[#FBF8F3] px-2.5 py-1.5">
          <span className="shrink-0 text-[11px] text-[#786D62]">{t("Or billed", "或直接填实付")}</span>
          <input
            type="number"
            step="0.01"
            min="0"
            placeholder={t(`Billed ${baseCurr}`, `实付 ${baseCurr}`)}
            value={convertedBaseVal}
            onChange={(e) => onChangeConvertedBaseVal(e.target.value)}
            className="w-full min-w-0 bg-transparent text-xs font-bold tabular-nums text-[#2F6F5E] focus:outline-none"
          />
          <span className="shrink-0 text-[11px] font-semibold text-[#2F6F5E]">{baseCurr}</span>
        </div>
      </div>

      {convertedBaseVal.trim() !== "" && Number(convertedBaseVal) > 0 && Number(amountStr) > 0 && (
        <div className="text-[11px] text-[#2F6F5E] font-medium tabular-nums">
          {t("Will save as ", "保存后将自动记为 ")}
          <strong>
            {Number(convertedBaseVal).toLocaleString(undefined, { maximumFractionDigits: 2 })} {baseCurr}
          </strong>{" "}
          {t(
            `(original ${Number(amountStr).toLocaleString()} ${foreignCurr} kept in notes)`,
            `（备注保留原价 ${Number(amountStr).toLocaleString()} ${foreignCurr}）`
          )}
        </div>
      )}
    </div>
  );
}

export default function BudgetPanel({
  tripId,
  days,
  expenses,
  receipts,
  summary,
  fxInfo,
  members,
  activeDayNumber,
  enableGroupSplit = true,
  enableReceiptInbox = true,
  isOffline = false,
  isSnapshotMode = false,
  pendingOfflineExpenses = [],
  pendingOfflineReceipts = [],
  onLocalAddExpense,
  onLocalDeleteOfflineExpense,
  onLocalQueueReceipt,
  onLocalDeleteOfflineReceipt,
  onRefresh,
}: Props) {
  const lang = useAppLang();
  const t = (en: string, zh: string) => tr(lang, en, zh);
  const catLabels = lang === "zh" ? CAT_LABELS_ZH : CAT_LABELS_EN;
  const baseCurr = summary?.base_currency || (lang === "zh" ? "CNY" : "USD");
  const currencies = useMemo(
    () => (summary?.prioritized_currencies?.length ? summary.prioritized_currencies : FALLBACK_CURRENCIES),
    [summary?.prioritized_currencies]
  );
  const defaultMember = lang === "zh" ? "我" : "Me";
  const allMembers = members.length > 0 ? members : [defaultMember];

  // Inline editable total budget
  const [editingBudget, setEditingBudget] = useState(false);
  const [budgetInput, setBudgetInput] = useState(String(summary?.total_budget ?? 0));
  const [actionError, setActionError] = useState<string | null>(null);

  const runSafeWrite = async (fn: () => Promise<void>) => {
    setActionError(null);
    try {
      await fn();
    } catch (err) {
      setActionError(err instanceof Error ? err.message : t("Action failed. Please retry.", "操作失败，请稍后重试"));
    }
  };

  // Member add & click-to-rename inline
  const [newMemberName, setNewMemberName] = useState("");
  const [showAddMember, setShowAddMember] = useState(false);
  const [renamingMember, setRenamingMember] = useState<string | null>(null);
  const [renameDraft, setRenameDraft] = useState("");

  // Donut chart active currency (strictly real per-currency totals)
  const presentCurrencies = useMemo(() => {
    const keys = Object.keys(summary?.by_category_by_currency || {});
    return keys.length > 0 ? keys : [baseCurr];
  }, [summary?.by_category_by_currency, baseCurr]);
  const [chartCurr, setChartCurr] = useState<string>(baseCurr);

  useEffect(() => {
    if (!presentCurrencies.includes(chartCurr)) {
      setChartCurr(presentCurrencies[0] || baseCurr);
    }
  }, [presentCurrencies, chartCurr, baseCurr]);

  // Add Expense Form with Dual-Sided FX State
  const [showAddExpense, setShowAddExpense] = useState(false);
  const [addCustomCurrMode, setAddCustomCurrMode] = useState(false);
  const [form, setForm] = useState({
    title: "",
    category: "food",
    day_number: activeDayNumber ?? 1,
    amount: "",
    currency: currencies[1] || baseCurr,
    rateMode: defaultRateMode(currencies[1] || baseCurr) as RateMode,
    rateVal: "",
    convertedBaseVal: "",
    paid_by: allMembers[0],
    split_between: allMembers,
    is_booked: true,
    notes: "",
  });

  // Edit Existing Expense Modal with Dual-Sided FX State
  const [editingExp, setEditingExp] = useState<Expense | null>(null);
  const [editCustomCurrMode, setEditCustomCurrMode] = useState(false);
  const [editDraft, setEditDraft] = useState({
    title: "",
    category: "other",
    day_number: 1,
    amount: "",
    currency: baseCurr,
    rateMode: "per1" as RateMode,
    rateVal: "",
    convertedBaseVal: "",
    paid_by: defaultMember,
    split_between: [defaultMember] as string[],
    is_booked: false,
    notes: "",
  });

  // Multi-photo Receipt Staging Inbox
  const [uploadStatus, setUploadStatus] = useState<string | null>(null);
  const [previewImgUrl, setPreviewImgUrl] = useState<string | null>(null);

  useEffect(() => {
    setBudgetInput(String(summary?.total_budget ?? 0));
  }, [summary?.total_budget]);

  const donutChartItems = useMemo(() => {
    const catMap = summary?.by_category_by_currency?.[chartCurr] || {};
    return Object.entries(catMap).map(([k, v]) => ({
      name: catLabels[k] || k,
      value: v,
    }));
  }, [summary, chartCurr, catLabels]);

  const groupedSettlements = useMemo(() => {
    const raw = summary?.settlements || [];
    const byPair = new Map<string, { from: string; to: string; parts: { amount: number; currency: string }[] }>();
    for (const s of raw) {
      const key = `${s.from_member}|||${s.to_member}`;
      if (!byPair.has(key)) {
        byPair.set(key, { from: s.from_member, to: s.to_member, parts: [] });
      }
      byPair.get(key)!.parts.push({ amount: s.amount, currency: s.currency });
    }
    return Array.from(byPair.values());
  }, [summary?.settlements]);

  const memberMultiBalances = useMemo(() => {
    const map = summary?.balances_by_currency || {};
    const currKeys = Object.keys(map);
    return allMembers.map((m) => {
      const entries: { currency: string; paid: number; share: number; net: number }[] = [];
      for (const c of currKeys) {
        const found = map[c]?.find((b) => b.member === m);
        if (found && (found.paid > 0 || found.share > 0 || Math.abs(found.net) > 0.01)) {
          entries.push({ currency: c, paid: found.paid, share: found.share, net: found.net });
        }
      }
      return { member: m, entries };
    });
  }, [summary?.balances_by_currency, allMembers]);

  const unconvertedForeignTotals = useMemo(() => {
    const totals = summary?.totals_by_currency || {};
    return Object.entries(totals).filter(([c, v]) => c !== baseCurr && Math.abs(v) > 0.001);
  }, [summary?.totals_by_currency, baseCurr]);

  // Dual-sided FX helpers for Add Form
  const syncAddFromRate = (amountStr: string, rateVal: string, rateMode: RateMode) => {
    const r1 = toRatePer1(rateVal, rateMode);
    const amt = Number(amountStr);
    const conv = r1 && amt > 0 ? String(Math.round(amt * r1 * 100) / 100) : "";
    setForm((prev) => ({ ...prev, amount: amountStr, rateVal, rateMode, convertedBaseVal: conv }));
  };

  const syncAddFromConverted = (convertedStr: string) => {
    const amt = Number(form.amount);
    const conv = Number(convertedStr);
    if (!convertedStr.trim() || Number.isNaN(conv) || conv <= 0 || amt <= 0) {
      setForm((prev) => ({ ...prev, convertedBaseVal: convertedStr, rateVal: "" }));
      return;
    }
    const r1 = conv / amt;
    setForm((prev) => ({
      ...prev,
      convertedBaseVal: convertedStr,
      rateVal: formatRateFromPer1(r1, prev.rateMode),
    }));
  };

  // Dual-sided FX helpers for Edit Modal
  const syncEditFromRate = (amountStr: string, rateVal: string, rateMode: RateMode) => {
    const r1 = toRatePer1(rateVal, rateMode);
    const amt = Number(amountStr);
    const conv = r1 && amt > 0 ? String(Math.round(amt * r1 * 100) / 100) : "";
    setEditDraft((prev) => ({ ...prev, amount: amountStr, rateVal, rateMode, convertedBaseVal: conv }));
  };

  const syncEditFromConverted = (convertedStr: string) => {
    const amt = Number(editDraft.amount);
    const conv = Number(convertedStr);
    if (!convertedStr.trim() || Number.isNaN(conv) || conv <= 0 || amt <= 0) {
      setEditDraft((prev) => ({ ...prev, convertedBaseVal: convertedStr, rateVal: "" }));
      return;
    }
    const r1 = conv / amt;
    setEditDraft((prev) => ({
      ...prev,
      convertedBaseVal: convertedStr,
      rateVal: formatRateFromPer1(r1, prev.rateMode),
    }));
  };

  const resolveExpenseSubmit = (
    rawAmount: string,
    currency: string,
    rateMode: RateMode,
    rateVal: string,
    convertedBaseVal: string,
    notes: string
  ): { amount: number; currency: string; notes: string } => {
    const amt = Number(rawAmount) || 0;
    const conv = Number(convertedBaseVal);
    if (currency !== baseCurr && convertedBaseVal.trim() !== "" && !Number.isNaN(conv) && conv > 0) {
      const rateDesc =
        rateVal.trim() !== ""
          ? rateMode === "per10000"
            ? `10000 ${currency}=${rateVal} ${baseCurr}`
            : rateMode === "per100"
            ? `100 ${currency}=${rateVal} ${baseCurr}`
            : rateMode === "inverse"
            ? `1 ${baseCurr}=${rateVal} ${currency}`
            : `1 ${currency}=${rateVal} ${baseCurr}`
          : "";
      const tag = `${t("Orig", "原")} ${amt.toLocaleString()} ${currency}${rateDesc ? ` (${rateDesc})` : ""}`;
      const merged = notes.trim()
        ? notes.includes(tag)
          ? notes.trim()
          : `${notes.trim()} · ${tag}`
        : tag;
      return { amount: Math.round(conv * 100) / 100, currency: baseCurr, notes: merged };
    }
    return { amount: amt, currency, notes: notes.trim() };
  };

  const handleSaveTotalBudget = async () => {
    const val = Number(budgetInput);
    if (Number.isNaN(val) || val < 0) {
      setActionError(t("Budget cannot be negative", "预算金额不能为负数"));
      return;
    }
    await runSafeWrite(async () => {
      await api.updateTrip(tripId, { total_budget: val });
      setEditingBudget(false);
      await onRefresh();
    });
  };

  const handleAddMember = async (e: React.FormEvent) => {
    e.preventDefault();
    const trimmed = newMemberName.trim();
    if (!trimmed) return;
    await runSafeWrite(async () => {
      const next = Array.from(new Set([...allMembers, trimmed]));
      await api.updateTrip(tripId, { members: next });
      setNewMemberName("");
      setShowAddMember(false);
      await onRefresh();
    });
  };

  const handleCommitRename = async (oldName: string) => {
    const nextName = renameDraft.trim();
    setRenamingMember(null);
    if (!nextName || nextName === oldName) return;
    await runSafeWrite(async () => {
      await api.renameMember(tripId, oldName, nextName);
      await onRefresh();
    });
  };

  const handleRemoveMember = async (name: string) => {
    if (allMembers.length <= 1) return;
    await runSafeWrite(async () => {
      const next = allMembers.filter((m) => m !== name);
      await api.updateTrip(tripId, { members: next });
      await onRefresh();
    });
  };

  const handleAddExpense = async (e: React.FormEvent) => {
    e.preventDefault();
    const normCurr = form.currency.trim().toUpperCase();
    if (!form.title.trim() || !form.amount || !/^[A-Z]{3}$/.test(normCurr)) return;
    const resolved = resolveExpenseSubmit(
      form.amount,
      normCurr,
      form.rateMode,
      form.rateVal,
      form.convertedBaseVal,
      form.notes
    );
    const expensePayload: OfflineExpenseDraftInput = {
      title: form.title.trim(),
      category: form.category,
      day_number: form.day_number || null,
      amount: resolved.amount,
      currency: resolved.currency,
      paid_by: form.paid_by,
      split_between: form.split_between.length ? form.split_between : [form.paid_by],
      is_booked: form.is_booked,
      notes: resolved.notes,
    };

    const offlineNow =
      isSnapshotMode ||
      isOffline ||
      (typeof navigator !== "undefined" && navigator.onLine === false);

    await runSafeWrite(async () => {
      if (offlineNow && onLocalAddExpense) {
        await onLocalAddExpense(expensePayload);
      } else {
        try {
          await api.createExpense(tripId, expensePayload);
          await onRefresh();
        } catch (err) {
          const isNetErr = !(err instanceof ApiError) || err.status >= 500;
          if (isNetErr && onLocalAddExpense) {
            await onLocalAddExpense(expensePayload);
          } else {
            throw err;
          }
        }
      }
      setForm({ ...form, title: "", amount: "", rateVal: "", convertedBaseVal: "", notes: "" });
      setAddCustomCurrMode(false);
      setShowAddExpense(false);
    });
  };

  const openEditModal = (exp: Expense) => {
    setEditingExp(exp);
    setEditCustomCurrMode(false);
    setEditDraft({
      title: exp.title,
      category: exp.category,
      day_number: exp.day_number ?? 1,
      amount: String(exp.amount),
      currency: exp.currency,
      rateMode: defaultRateMode(exp.currency),
      rateVal: "",
      convertedBaseVal: "",
      paid_by: exp.paid_by || allMembers[0],
      split_between: exp.split_between?.length ? exp.split_between : [exp.paid_by || allMembers[0]],
      is_booked: exp.is_booked,
      notes: exp.notes || "",
    });
  };

  const handleSaveEditExpense = async (e: React.FormEvent) => {
    e.preventDefault();
    const normCurr = editDraft.currency.trim().toUpperCase();
    if (!editingExp || !editDraft.title.trim() || !/^[A-Z]{3}$/.test(normCurr)) return;
    const resolved = resolveExpenseSubmit(
      editDraft.amount,
      normCurr,
      editDraft.rateMode,
      editDraft.rateVal,
      editDraft.convertedBaseVal,
      editDraft.notes
    );
    await runSafeWrite(async () => {
      await api.updateExpense(tripId, editingExp.id, {
        title: editDraft.title.trim(),
        category: editDraft.category,
        day_number: editDraft.day_number || null,
        amount: resolved.amount,
        currency: resolved.currency,
        paid_by: editDraft.paid_by,
        split_between: editDraft.split_between.length ? editDraft.split_between : [editDraft.paid_by],
        is_booked: editDraft.is_booked,
        notes: resolved.notes,
      });
      setEditingExp(null);
      await onRefresh();
    });
  };

  const handleUploadReceipts = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const files = Array.from(e.target.files || []);
    if (files.length === 0) return;
    setActionError(null);
    const offlineNow =
      isSnapshotMode ||
      isOffline ||
      (typeof navigator !== "undefined" && navigator.onLine === false);
    let uploadedOnline = false;
    try {
      for (let i = 0; i < files.length; i++) {
        setUploadStatus(
          offlineNow
            ? files.length > 1
              ? t(`Staging (${i + 1}/${files.length})…`, `本地暂存 (${i + 1}/${files.length})…`)
              : t("Staging…", "本地暂存…")
            : files.length > 1
            ? t(`Uploading (${i + 1}/${files.length})…`, `上传中 (${i + 1}/${files.length})…`)
            : t("Uploading…", "上传中…")
        );
        const opts = {
          day_number: activeDayNumber ?? 1,
          uploaded_by: allMembers[0],
          note: "",
        };
        if (offlineNow && onLocalQueueReceipt) {
          // handleLocalQueueReceipt compresses once internally — avoid double-compression
          await onLocalQueueReceipt(files[i], opts);
        } else {
          const compressedFile = await compressReceiptImage(files[i]);
          try {
            await api.uploadReceipt(tripId, compressedFile, opts);
            uploadedOnline = true;
          } catch (err) {
            const isNetErr = !(err instanceof ApiError) || err.status >= 500;
            if (isNetErr && onLocalQueueReceipt) {
              await onLocalQueueReceipt(compressedFile, { ...opts, alreadyCompressed: true });
            } else {
              throw err;
            }
          }
        }
      }
      if (uploadedOnline) {
        await onRefresh();
      }
    } catch (err) {
      setActionError(err instanceof Error ? err.message : t("Failed to upload receipt", "上传小票失败"));
    } finally {
      setUploadStatus(null);
      e.target.value = "";
    }
  };

  const handleClearAllReceipts = async () => {
    await runSafeWrite(async () => {
      await api.clearPendingReceipts(tripId);
      await onRefresh();
    });
  };

  const toggleSplitMember = (list: string[], member: string): string[] =>
    list.includes(member) ? list.filter((m) => m !== member) : [...list, member];

  const pendingReceipts = receipts.filter((r) => r.status === "pending");
  const totalPendingReceipts = pendingReceipts.length + pendingOfflineReceipts.length;

  return (
    <div className="space-y-4">
      {actionError && (
        <div className="flex items-center justify-between gap-2 rounded-xl border border-[#E7C2B0] bg-[#FDF0E9] px-4 py-2.5 text-xs text-[#9A4720]">
          <span>⚠️ {actionError}</span>
          <button
            type="button"
            onClick={() => setActionError(null)}
            className="rounded px-1.5 py-0.5 font-semibold hover:bg-[#F7DFD2] cursor-pointer"
          >
            ✕
          </button>
        </div>
      )}

      {/* Subtle Daily Live Reference FX Strip (Reference only — never auto-converts unconverted ledger items!) */}
      {fxInfo?.reference && (
        <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[#EFE7DB] bg-white/90 px-4 py-2 text-xs text-[#6B5F54]">
          <span className="tabular-nums font-medium">
            {t("Today's Ref. FX: ", "今日参考汇率：")}
            <strong className="text-[#2C2621]">{fxInfo.reference.display_text}</strong>
          </span>
          <span className="tabular-nums text-[11px] text-[#A89B8D]">
            1 {fxInfo.reference.base_currency} ≈ {fxInfo.reference.inverse_rate} {fxInfo.reference.local_currency}
          </span>
        </div>
      )}

      {/* KPI Cards */}
      {summary && (
        <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
          <div className="rounded-2xl border border-[#E8DFD1] bg-white p-4 shadow-[0_1px_2px_rgba(44,38,33,0.04)]">
            <div className="flex items-center justify-between text-xs font-medium text-[#786D62]">
              <span>{t("Trip Budget", "行程总预算")}</span>
              {!editingBudget && !isSnapshotMode && (
                <button
                  onClick={() => setEditingBudget(true)}
                  className="inline-flex items-center gap-1 rounded-md px-1.5 py-0.5 text-[11px] font-semibold text-[#2C2621] hover:bg-[#F3ECE1] cursor-pointer"
                >
                  <Pencil className="h-3 w-3" />
                  {t("Edit", "修改")}
                </button>
              )}
            </div>
            {editingBudget && !isSnapshotMode ? (
              <div className="mt-1.5 flex items-center gap-1.5">
                <input
                  autoFocus
                  type="number"
                  min={0}
                  value={budgetInput}
                  onChange={(e) => setBudgetInput(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter") handleSaveTotalBudget();
                    if (e.key === "Escape") setEditingBudget(false);
                  }}
                  className="w-full rounded-lg border border-[#C96A3B] bg-[#FBF8F3] px-2 py-1 text-lg font-extrabold tabular-nums focus:outline-none"
                />
                <button
                  onClick={handleSaveTotalBudget}
                  className="rounded-lg bg-[#2F6F5E] p-1.5 text-white cursor-pointer"
                  title={t("Save budget", "保存总预算")}
                >
                  <Check className="h-4 w-4" />
                </button>
              </div>
            ) : isSnapshotMode ? (
              <div className="mt-1.5 text-left tabular-nums text-xl sm:text-2xl font-extrabold text-[#2C2621]">
                {summary.total_budget.toLocaleString(undefined, { maximumFractionDigits: 0 })}
                <span className="ml-1 text-xs font-semibold text-[#A89B8D]">{baseCurr}</span>
              </div>
            ) : (
              <button
                onClick={() => setEditingBudget(true)}
                className="mt-1.5 text-left tabular-nums text-xl sm:text-2xl font-extrabold text-[#2C2621] hover:text-[#C96A3B] transition cursor-pointer"
                title={t("Click to edit budget", "点击修改总预算")}
              >
                {summary.total_budget.toLocaleString(undefined, { maximumFractionDigits: 0 })}
                <span className="ml-1 text-xs font-semibold text-[#A89B8D]">{baseCurr}</span>
              </button>
            )}
          </div>

          <div className="rounded-2xl border border-[#E8DFD1] bg-white p-4 shadow-[0_1px_2px_rgba(44,38,33,0.04)]">
            <div className="text-xs font-medium text-[#786D62]">{t("Total Logged", "当前总花费")}</div>
            <div className="mt-1.5 tabular-nums text-base sm:text-lg font-extrabold leading-snug text-[#C96A3B]">
              {formatCurrencyMap(summary.totals_by_currency, baseCurr)}
            </div>
          </div>

          <div className="rounded-2xl border border-[#E8DFD1] bg-white p-4 shadow-[0_1px_2px_rgba(44,38,33,0.04)]">
            <div className="text-xs font-medium text-[#786D62]">{t("Paid / Booked", "已实际支出")}</div>
            <div className="mt-1.5 tabular-nums text-base sm:text-lg font-extrabold leading-snug text-[#2F6F5E]">
              {formatCurrencyMap(summary.booked_by_currency, baseCurr)}
            </div>
          </div>

          <div className="rounded-2xl border border-[#E8DFD1] bg-white p-4 shadow-[0_1px_2px_rgba(44,38,33,0.04)]">
            <div className="text-xs font-medium text-[#786D62]">
              {summary.remaining >= 0 ? t("Remaining", "预算结余") : t("Over Budget", "超出预算")}
            </div>
            <div
              className={`mt-1.5 tabular-nums text-xl sm:text-2xl font-extrabold ${
                summary.remaining >= 0 ? "text-[#2F6F5E]" : "text-[#C96A3B]"
              }`}
            >
              {Math.abs(summary.remaining).toLocaleString(undefined, { maximumFractionDigits: 0 })}
              <span className="ml-1 text-xs font-semibold text-[#A89B8D]">{baseCurr}</span>
            </div>
            {unconvertedForeignTotals.length > 0 && (
              <div className="mt-0.5 text-[10px] tabular-nums text-[#9A8A78]">
                {t("Plus ", "另含 ")}
                {unconvertedForeignTotals
                  .map(([c, v]) => `${v.toLocaleString()} ${c}`)
                  .join(" + ")}
              </div>
            )}
          </div>
        </div>
      )}

      {/* 📸 Multi-Photo Receipt Staging Box (With clean 1-line Agent OCR hint) */}
      {enableReceiptInbox && (
        <div className="rounded-2xl border border-[#E8DFD1] bg-white p-4 sm:p-5 shadow-[0_1px_2px_rgba(44,38,33,0.04)]">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div>
              <h3 className="flex items-center gap-2 text-sm font-bold text-[#2C2621]">
                <Receipt className="h-4 w-4 text-[#C96A3B]" />
                {t("Receipt Inbox", "小票拍照箱")}
                {totalPendingReceipts > 0 && (
                  <span className="rounded-full bg-[#C96A3B] px-2 py-0.5 text-[10px] font-bold text-white">
                    {t(`${totalPendingReceipts} staged`, `${totalPendingReceipts} 张暂存`)}
                  </span>
                )}
              </h3>
              <p className="mt-0.5 text-xs text-[#786D62]">
                {isSnapshotMode
                  ? t(
                      "Snap receipts even in airplane mode—stored locally in IndexedDB until you share them to your Personal Agent for OCR.",
                      "断网也能先拍小票暂存在本机 IndexedDB，回到有网环境后再发给 Personal Agent 识图入账。"
                    )
                  : t(
                      'Staged photos stay here until you tell your Agent "OCR my receipt inbox and log the expenses."',
                      "照片暂存于此，随时对你的 Agent 说“把我小票拍照箱里的照片识别并记入消费明细”即可自动入账。"
                    )}
              </p>
            </div>

            <div className="flex flex-wrap items-center gap-2">
              {pendingOfflineReceipts.length > 0 && (
                <button
                  type="button"
                  onClick={async () => {
                    await shareReceiptFilesToAgent(
                      pendingOfflineReceipts,
                      t(`Trip #${tripId}`, `行程 #${tripId}`),
                      lang
                    );
                  }}
                  className="inline-flex items-center gap-1 rounded-xl bg-[#2F6F5E] px-3 py-2 text-xs font-semibold text-white hover:bg-[#25594B] cursor-pointer"
                >
                  <Share2 className="h-3.5 w-3.5" />
                  {t(`Share to Agent (${pendingOfflineReceipts.length})`, `分享小票给 Agent (${pendingOfflineReceipts.length})`)}
                </button>
              )}
              {pendingReceipts.length > 0 && (
                <button
                  type="button"
                  onClick={handleClearAllReceipts}
                  className="inline-flex items-center gap-1 rounded-xl border border-[#E8DFD1] bg-[#FBF8F3] px-3 py-2 text-xs font-semibold text-[#786D62] hover:border-[#E7C2B0] hover:bg-[#FDF0E9] hover:text-[#C96A3B] cursor-pointer"
                >
                  <Trash2 className="h-3.5 w-3.5" />
                  {t("Clear All", "清空全部")}
                </button>
              )}
              <label className="inline-flex items-center gap-1.5 rounded-xl bg-[#C96A3B] px-3.5 py-2 text-xs font-semibold text-white hover:bg-[#B2562A] cursor-pointer">
                <Camera className="h-3.5 w-3.5" />
                {uploadStatus || t("Take Photo", "直接拍照")}
                <input
                  type="file"
                  accept="image/*"
                  capture="environment"
                  onChange={handleUploadReceipts}
                  className="hidden"
                />
              </label>
              <label className="inline-flex items-center gap-1.5 rounded-xl border border-[#E8DFD1] bg-[#FBF8F3] px-3.5 py-2 text-xs font-semibold text-[#2C2621] hover:bg-[#F3ECE1] cursor-pointer">
                <ImagePlus className="h-3.5 w-3.5 text-[#2F6F5E]" />
                {t("Upload Photos", "上传多张照片")}
                <input
                  type="file"
                  accept="image/*"
                  multiple
                  onChange={handleUploadReceipts}
                  className="hidden"
                />
              </label>
            </div>
          </div>

          {totalPendingReceipts > 0 && (
            <div className="mt-4 grid grid-cols-3 gap-2.5 sm:grid-cols-4 md:grid-cols-5 lg:grid-cols-6">
              {pendingOfflineReceipts.map((r) => (
                <div
                  key={r.client_id}
                  className="group relative overflow-hidden rounded-xl border border-amber-300 bg-amber-50/40"
                >
                  <div
                    onClick={() => setPreviewImgUrl(r.objectUrl)}
                    className="relative h-24 w-full overflow-hidden bg-[#F4EFE6] cursor-pointer"
                  >
                    {/* eslint-disable-next-line @next/next/no-img-element */}
                    <img
                      src={r.objectUrl}
                      alt={r.file_name}
                      className="h-full w-full object-cover transition group-hover:scale-105"
                    />
                    <span className="absolute bottom-1 left-1 rounded bg-amber-700/90 px-1.5 py-0.5 text-[9px] font-semibold text-white">
                      {t("Local Draft", "本地暂存")}
                    </span>
                  </div>
                  {onLocalDeleteOfflineReceipt && (
                    <button
                      type="button"
                      onClick={async (e) => {
                        e.stopPropagation();
                        await onLocalDeleteOfflineReceipt(r.client_id);
                      }}
                      className="absolute right-1.5 top-1.5 flex h-6 w-6 items-center justify-center rounded-full bg-[#2C2621]/70 text-white hover:bg-[#C96A3B] cursor-pointer"
                      title={t("Remove local photo", "删除本地暂存照片")}
                    >
                      <X className="h-3.5 w-3.5" />
                    </button>
                  )}
                </div>
              ))}
              {pendingReceipts.map((r) => {
                const imgUrl = fullAssetUrl(r.image_url) || "";
                return (
                  <div
                    key={r.id}
                    className="group relative overflow-hidden rounded-xl border border-[#EAE1D3] bg-[#FDFCFA]"
                  >
                    <div
                      onClick={() => setPreviewImgUrl(imgUrl)}
                      className="relative h-24 w-full overflow-hidden bg-[#F4EFE6] cursor-pointer"
                    >
                      {/* eslint-disable-next-line @next/next/no-img-element */}
                      <img
                        src={imgUrl}
                        alt={r.original_filename}
                        className="h-full w-full object-cover transition group-hover:scale-105"
                      />
                    </div>
                    <button
                      type="button"
                      onClick={(e) => {
                        e.stopPropagation();
                        void runSafeWrite(async () => {
                          await api.deleteReceipt(tripId, r.id);
                          await onRefresh();
                        });
                      }}
                      className="absolute right-1.5 top-1.5 flex h-6 w-6 items-center justify-center rounded-full bg-[#2C2621]/70 text-white hover:bg-[#C96A3B] cursor-pointer"
                      title={t("Remove photo", "取消此照片")}
                    >
                      <X className="h-3.5 w-3.5" />
                    </button>
                  </div>
                );
              })}
            </div>
          )}
        </div>
      )}

      {/* Main Split */}
      <div className="grid grid-cols-1 gap-4 lg:grid-cols-12">
        <div className="lg:col-span-5 space-y-4">
          {enableGroupSplit && (
            <div className="rounded-2xl border border-[#E8DFD1] bg-white p-4 shadow-[0_1px_2px_rgba(44,38,33,0.04)]">
              <div className="flex items-center justify-between">
                <h3 className="flex items-center gap-1.5 text-sm font-bold text-[#2C2621]">
                  <Users className="h-4 w-4 text-[#2F6F5E]" />
                  {t("Travelers & Split Settlement", "同行成员与 AA 结算")}
                </h3>
                {!isSnapshotMode && (
                  <button
                    onClick={() => setShowAddMember((v) => !v)}
                    className="inline-flex items-center gap-1 rounded-lg border border-[#E8DFD1] bg-[#FBF8F3] px-2 py-1 text-[11px] font-semibold text-[#2C2621] hover:bg-[#F3ECE1] cursor-pointer"
                  >
                    <Plus className="h-3 w-3" />
                    {t("Add", "加成员")}
                  </button>
                )}
              </div>

              {showAddMember && !isSnapshotMode && (
                <form onSubmit={handleAddMember} className="mt-2.5 flex gap-2">
                  <input
                    autoFocus
                    value={newMemberName}
                    onChange={(e) => setNewMemberName(e.target.value)}
                    placeholder={t("Member name", "成员名称")}
                    className="flex-1 rounded-lg border border-[#DFD3C3] bg-[#FBF8F3] px-2.5 py-1.5 text-xs"
                  />
                  <button
                    type="submit"
                    className="rounded-lg bg-[#2C2621] px-3 py-1.5 text-xs font-semibold text-white cursor-pointer"
                  >
                    {t("Add", "添加")}
                  </button>
                </form>
              )}

              <div className="mt-2.5 flex flex-wrap gap-1.5">
                {allMembers.map((m) =>
                  renamingMember === m && !isSnapshotMode ? (
                    <form
                      key={m}
                      onSubmit={(e) => {
                        e.preventDefault();
                        handleCommitRename(m);
                      }}
                      className="inline-flex items-center gap-1 rounded-full border border-[#C96A3B] bg-white px-2 py-0.5"
                    >
                      <input
                        autoFocus
                        value={renameDraft}
                        onChange={(e) => setRenameDraft(e.target.value)}
                        onBlur={() => handleCommitRename(m)}
                        onKeyDown={(e) => {
                          if (e.key === "Escape") setRenamingMember(null);
                        }}
                        className="w-20 bg-transparent text-xs font-semibold text-[#2C2621] focus:outline-none"
                      />
                      <button
                        type="submit"
                        onMouseDown={(e) => e.preventDefault()}
                        className="text-[#2F6F5E] cursor-pointer"
                      >
                        <Check className="h-3 w-3" />
                      </button>
                    </form>
                  ) : (
                    <span
                      key={m}
                      className="inline-flex items-center gap-1 rounded-full border border-[#E8DFD1] bg-[#FBF8F3] px-2.5 py-0.5 text-xs font-medium text-[#2C2621]"
                    >
                      {isSnapshotMode ? (
                        <span>{m}</span>
                      ) : (
                        <button
                          type="button"
                          onClick={() => {
                            setRenamingMember(m);
                            setRenameDraft(m);
                          }}
                          title={t("Click to rename", "点击修改昵称")}
                          className="hover:text-[#C96A3B] cursor-pointer"
                        >
                          {m}
                        </button>
                      )}
                      {!isSnapshotMode && allMembers.length > 1 && (
                        <button
                          type="button"
                          onClick={() => handleRemoveMember(m)}
                          className="text-[#B0A496] hover:text-[#C96A3B] cursor-pointer"
                          title={t("Remove member", "移除成员")}
                        >
                          <X className="h-3 w-3" />
                        </button>
                      )}
                    </span>
                  )
                )}
              </div>

              {memberMultiBalances.some((m) => m.entries.length > 0) && (
                <div className="mt-3 space-y-2 border-t border-[#F2ECE2] pt-3 text-xs">
                  {memberMultiBalances.map((row) => (
                    <div key={row.member} className="flex items-start justify-between gap-2">
                      <span className="font-semibold text-[#2C2621] pt-0.5">{row.member}</span>
                      <div className="flex flex-col items-end gap-0.5 tabular-nums">
                        {row.entries.length === 0 ? (
                          <span className="text-[#A89B8D]">0</span>
                        ) : (
                          row.entries.map((e) => (
                            <div key={e.currency} className="flex items-center gap-2">
                              <span className="text-[11px] text-[#786D62]">
                                {t(
                                  `Paid ${e.paid.toLocaleString()} / Share ${e.share.toLocaleString()}`,
                                  `垫 ${e.paid.toLocaleString()} / 摊 ${e.share.toLocaleString()}`
                                )}
                              </span>
                              <span
                                className={`font-bold ${
                                  e.net > 0
                                    ? "text-[#2F6F5E]"
                                    : e.net < 0
                                    ? "text-[#C96A3B]"
                                    : "text-[#A89B8D]"
                                }`}
                              >
                                {e.net > 0 ? `+${e.net.toLocaleString()}` : e.net.toLocaleString()}{" "}
                                {e.currency}
                              </span>
                            </div>
                          ))
                        )}
                      </div>
                    </div>
                  ))}
                </div>
              )}

              {groupedSettlements.length > 0 && (
                <div className="mt-3 rounded-xl bg-[#FBF8F3] border border-[#EFE7DB] p-3 space-y-1.5">
                  <div className="text-[11px] font-bold text-[#786D62]">
                    {t("Suggested Settlements", "结清建议")}
                  </div>
                  {groupedSettlements.map((s, i) => (
                    <div key={i} className="flex items-center justify-between gap-2 text-xs">
                      <span className="flex items-center gap-1.5 font-semibold text-[#2C2621]">
                        {s.from}
                        <ArrowRight className="h-3.5 w-3.5 text-[#C96A3B]" />
                        {s.to}
                      </span>
                      <span className="tabular-nums font-bold text-[#C96A3B] text-right">
                        {s.parts
                          .map((p) => `${p.amount.toLocaleString()} ${p.currency}`)
                          .join(" + ")}
                      </span>
                    </div>
                  ))}
                </div>
              )}
            </div>
          )}

          <div className="rounded-2xl border border-[#E8DFD1] bg-white p-4 shadow-[0_1px_2px_rgba(44,38,33,0.04)]">
            <div className="flex items-center justify-between">
              <h3 className="text-sm font-bold text-[#2C2621]">{t("Spending by Category", "分类占比")}</h3>
              {presentCurrencies.length > 1 && (
                <div className="flex items-center gap-1 rounded-lg bg-[#F3ECE1] p-0.5">
                  {presentCurrencies.map((c) => (
                    <button
                      key={c}
                      type="button"
                      onClick={() => setChartCurr(c)}
                      className={`rounded-md px-2 py-0.5 text-[11px] font-semibold transition cursor-pointer ${
                        chartCurr === c
                          ? "bg-white text-[#C96A3B] shadow-xs"
                          : "text-[#6B5F54]"
                      }`}
                    >
                      {c}
                    </button>
                  ))}
                </div>
              )}
            </div>
            <CategoryDonutSvgChart key={chartCurr} items={donutChartItems} currency={chartCurr} />
          </div>
        </div>

        {/* Right Column: Editable Expense Ledger */}
        <div className="lg:col-span-7 rounded-2xl border border-[#E8DFD1] bg-white p-4 sm:p-5 shadow-[0_1px_2px_rgba(44,38,33,0.04)]">
          <div className="flex items-center justify-between gap-2">
            <h3 className="text-sm font-bold text-[#2C2621]">{t("Expenses", "消费明细")}</h3>
            <button
              onClick={() => {
                const defaultCurr = currencies[1] || baseCurr;
                setForm((prev) => ({
                  ...prev,
                  currency: defaultCurr,
                  rateMode: defaultRateMode(defaultCurr),
                  rateVal: "",
                  convertedBaseVal: "",
                  paid_by: allMembers[0],
                  split_between: allMembers,
                }));
                setShowAddExpense((v) => !v);
              }}
              className="inline-flex items-center gap-1 rounded-xl bg-[#C96A3B] px-3 py-1.5 text-xs font-semibold text-white hover:bg-[#B2562A] cursor-pointer"
            >
              <Plus className="h-3.5 w-3.5" />
              {t("Log Expense", "记一笔")}
            </button>
          </div>

          {showAddExpense && (
            <form
              onSubmit={handleAddExpense}
              className="mt-3 grid grid-cols-1 gap-2.5 rounded-xl border border-[#E8DFD1] bg-[#FBF8F3] p-3.5 sm:grid-cols-6"
            >
              <input
                required
                placeholder={t("Expense title", "消费项目")}
                value={form.title}
                onChange={(e) => setForm({ ...form, title: e.target.value })}
                className="sm:col-span-3 rounded-lg border border-[#DFD3C3] bg-white px-3 py-2 text-xs"
              />
              <select
                value={form.category}
                onChange={(e) => setForm({ ...form, category: e.target.value })}
                className="sm:col-span-2 rounded-lg border border-[#DFD3C3] bg-white px-2.5 py-2 text-xs"
              >
                {Object.entries(catLabels).map(([k, label]) => (
                  <option key={k} value={k}>
                    {label}
                  </option>
                ))}
              </select>
              <select
                value={form.day_number}
                onChange={(e) => setForm({ ...form, day_number: Number(e.target.value) })}
                className="rounded-lg border border-[#DFD3C3] bg-white px-2 py-2 text-xs"
              >
                {days.map((d) => (
                  <option key={d.id} value={d.day_number}>
                    Day {d.day_number}
                  </option>
                ))}
              </select>

              <input
                required
                type="number"
                step="0.01"
                min="0"
                placeholder={t("Amount", "金额")}
                value={form.amount}
                onChange={(e) => syncAddFromRate(e.target.value, form.rateVal, form.rateMode)}
                className="sm:col-span-2 rounded-lg border border-[#DFD3C3] bg-white px-3 py-2 text-xs"
              />
              {addCustomCurrMode ? (
                <div className="flex items-center gap-1 rounded-lg border border-[#C96A3B] bg-white px-2 py-1.5">
                  <input
                    autoFocus
                    required
                    maxLength={3}
                    placeholder={t("e.g. VND", "如 VND")}
                    value={form.currency}
                    onChange={(e) => {
                      const nextCurr = e.target.value.toUpperCase().replace(/[^A-Z]/g, "");
                      setForm({
                        ...form,
                        currency: nextCurr,
                        rateMode: defaultRateMode(nextCurr),
                        rateVal: "",
                        convertedBaseVal: "",
                      });
                    }}
                    className="w-full min-w-0 bg-transparent text-xs font-semibold uppercase text-[#2C2621] focus:outline-none"
                  />
                  <button
                    type="button"
                    onClick={() => {
                      const fallback = currencies[1] || baseCurr;
                      setAddCustomCurrMode(false);
                      setForm({
                        ...form,
                        currency: fallback,
                        rateMode: defaultRateMode(fallback),
                        rateVal: "",
                        convertedBaseVal: "",
                      });
                    }}
                    title={t("Back to list", "返回币种列表")}
                    className="shrink-0 text-[#A89B8D] hover:text-[#2C2621] cursor-pointer"
                  >
                    <X className="h-3.5 w-3.5" />
                  </button>
                </div>
              ) : (
                <select
                  value={currencies.includes(form.currency) ? form.currency : currencies[0] || baseCurr}
                  onChange={(e) => {
                    const nextCurr = e.target.value;
                    if (nextCurr === CUSTOM_CURRENCY_SENTINEL) {
                      setAddCustomCurrMode(true);
                      setForm({ ...form, currency: "", rateVal: "", convertedBaseVal: "" });
                      return;
                    }
                    setForm({
                      ...form,
                      currency: nextCurr,
                      rateMode: defaultRateMode(nextCurr),
                      rateVal: "",
                      convertedBaseVal: "",
                    });
                  }}
                  className="rounded-lg border border-[#DFD3C3] bg-white px-2 py-2 text-xs font-semibold"
                >
                  {currencies.map((c) => (
                    <option key={c} value={c}>
                      {c}
                    </option>
                  ))}
                  <option value={CUSTOM_CURRENCY_SENTINEL}>{t("Other…", "其他币种…")}</option>
                </select>
              )}
              <select
                value={form.paid_by}
                onChange={(e) => setForm({ ...form, paid_by: e.target.value })}
                className="sm:col-span-2 rounded-lg border border-[#DFD3C3] bg-white px-2 py-2 text-xs"
              >
                {allMembers.map((m) => (
                  <option key={m} value={m}>
                    {t(`Paid by: ${m}`, `付款人：${m}`)}
                  </option>
                ))}
              </select>
              <label className="inline-flex items-center gap-1 text-xs text-[#4F453D]">
                <input
                  type="checkbox"
                  checked={form.is_booked}
                  onChange={(e) => setForm({ ...form, is_booked: e.target.checked })}
                />
                {t("Paid", "已支付")}
              </label>

              {form.currency.length === 3 && form.currency !== baseCurr && (
                <div className="sm:col-span-6">
                  <DualCurrencyConverter
                    amountStr={form.amount}
                    foreignCurr={form.currency}
                    baseCurr={baseCurr}
                    rateMode={form.rateMode}
                    rateVal={form.rateVal}
                    convertedBaseVal={form.convertedBaseVal}
                    liveRatePer1={fxInfo?.rates_to_base?.[form.currency]}
                    onChangeMode={(nextMode) => {
                      const curR1 = toRatePer1(form.rateVal, form.rateMode);
                      const nextRateStr = curR1 ? formatRateFromPer1(curR1, nextMode) : "";
                      syncAddFromRate(form.amount, nextRateStr, nextMode);
                    }}
                    onChangeRateVal={(val) => syncAddFromRate(form.amount, val, form.rateMode)}
                    onChangeConvertedBaseVal={syncAddFromConverted}
                    onApplyLiveRate={() => {
                      const r1 = fxInfo?.rates_to_base?.[form.currency];
                      if (r1) syncAddFromRate(form.amount, formatRateFromPer1(r1, form.rateMode), form.rateMode);
                    }}
                  />
                </div>
              )}

              <div className="sm:col-span-6 flex flex-wrap items-center gap-1.5 text-xs">
                <span className="text-[#786D62]">{t("Split:", "平摊人：")}</span>
                {allMembers.map((m) => {
                  const active = form.split_between.includes(m);
                  return (
                    <button
                      type="button"
                      key={m}
                      onClick={() =>
                        setForm({ ...form, split_between: toggleSplitMember(form.split_between, m) })
                      }
                      className={`rounded-full px-2.5 py-0.5 text-xs font-semibold cursor-pointer ${
                        active ? "bg-[#2C2621] text-white" : "border border-[#DFD3C3] bg-white text-[#786D62]"
                      }`}
                    >
                      {m}
                    </button>
                  );
                })}
              </div>

              <input
                placeholder={t("Notes (optional)", "备注（可选）")}
                value={form.notes}
                onChange={(e) => setForm({ ...form, notes: e.target.value })}
                className="sm:col-span-4 rounded-lg border border-[#DFD3C3] bg-white px-3 py-2 text-xs"
              />
              <div className="sm:col-span-2 flex justify-end gap-2">
                <button
                  type="button"
                  onClick={() => setShowAddExpense(false)}
                  className="rounded-lg border border-[#DFD3C3] bg-white px-3 py-1.5 text-xs cursor-pointer"
                >
                  {t("Cancel", "取消")}
                </button>
                <button
                  type="submit"
                  className="rounded-lg bg-[#C96A3B] px-4 py-1.5 text-xs font-semibold text-white cursor-pointer"
                >
                  {t("Save", "保存")}
                </button>
              </div>
            </form>
          )}

          {/* Expense Rows */}
          <div className="mt-3 divide-y divide-[#F2ECE2]">
            {pendingOfflineExpenses.map((exp) => (
              <div
                key={exp.client_id}
                className="group flex items-center justify-between gap-2 py-3 px-2 -mx-2 rounded-xl bg-amber-50/40 text-xs"
              >
                <div className="flex items-start gap-2.5 min-w-0">
                  <div className="mt-0.5 shrink-0">
                    {exp.is_booked ? (
                      <CheckCircle2 className="h-4 w-4 text-[#2F6F5E]" />
                    ) : (
                      <Circle className="h-4 w-4 text-[#D4C6B4]" />
                    )}
                  </div>
                  <div className="min-w-0">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span className="font-semibold text-[#2C2621]">{exp.title}</span>
                      <span className="rounded bg-amber-100 px-1.5 py-0.5 text-[10px] font-semibold text-amber-800">
                        {isSnapshotMode
                          ? t("Offline · Sync to Agent", "离线新记 · 待同步给 Agent")
                          : t("Offline · Pending sync", "离线暂存 · 待同步")}
                      </span>
                      <span className="rounded bg-[#F3ECE1] px-1.5 py-0.5 text-[10px] text-[#5C4D40]">
                        {catLabels[exp.category] || exp.category}
                      </span>
                      {exp.day_number && (
                        <span className="text-[10px] text-[#A89B8D]">Day {exp.day_number}</span>
                      )}
                    </div>
                    <div className="mt-0.5 text-[11px] text-[#786D62]">
                      <span>{t(`Paid by ${exp.paid_by}`, `${exp.paid_by} 付`)}</span>
                      <span> · {t(`Split: ${exp.split_between.join(" / ")}`, `${exp.split_between.join(" / ")} 分摊`)}</span>
                      {exp.notes && <span className="text-[#5C4D40]"> · {exp.notes}</span>}
                    </div>
                  </div>
                </div>

                <div className="flex items-center gap-2.5 shrink-0">
                  <div className="text-right tabular-nums">
                    <div className="font-bold text-[#2C2621]">
                      {exp.amount.toLocaleString()} {exp.currency}
                    </div>
                  </div>
                  {onLocalDeleteOfflineExpense && (
                    <button
                      type="button"
                      onClick={() => void onLocalDeleteOfflineExpense(exp.client_id)}
                      className="text-[#B0A496] hover:text-[#C96A3B] cursor-pointer"
                      title={t("Delete offline expense", "删除此条离线账单")}
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                    </button>
                  )}
                </div>
              </div>
            ))}
            {expenses.map((exp) => {
              const receiptUrl = fullAssetUrl(exp.receipt_image_url);
              return (
                <div
                  key={exp.id}
                  onClick={() => {
                    if (!isSnapshotMode) openEditModal(exp);
                  }}
                  className={`group flex items-center justify-between gap-2 py-3 px-2 -mx-2 rounded-xl hover:bg-[#FBF8F3] transition text-xs ${
                    isSnapshotMode ? "" : "cursor-pointer"
                  }`}
                >
                  <div className="flex items-start gap-2.5 min-w-0">
                    <button
                      onClick={async (e) => {
                        e.stopPropagation();
                        if (isSnapshotMode || isOffline) {
                          setActionError(
                            t(
                              "Existing expenses are read-only offline/in snapshot mode. Add new offline expenses and sync them to your Agent later.",
                              "离线或只读快照模式下暂不支持修改已有服务端账单状态，你可以新增离线账单并在有网时同步给 Agent。"
                            )
                          );
                          return;
                        }
                        await runSafeWrite(async () => {
                          await api.updateExpense(tripId, exp.id, { is_booked: !exp.is_booked });
                          await onRefresh();
                        });
                      }}
                      disabled={isSnapshotMode || isOffline}
                      title={
                        isSnapshotMode || isOffline
                          ? t("Read-only offline/snapshot", "离线/快照模式只读")
                          : t("Toggle paid / planned", "切换已支付 / 计划中")
                      }
                      className={`mt-0.5 shrink-0 ${isSnapshotMode || isOffline ? "opacity-75 cursor-default" : "cursor-pointer"}`}
                    >
                      {exp.is_booked ? (
                        <CheckCircle2 className="h-4 w-4 text-[#2F6F5E]" />
                      ) : (
                        <Circle className="h-4 w-4 text-[#D4C6B4]" />
                      )}
                    </button>
                    <div className="min-w-0">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="font-semibold text-[#2C2621]">{exp.title}</span>
                        <span className="rounded bg-[#F3ECE1] px-1.5 py-0.5 text-[10px] text-[#5C4D40]">
                          {catLabels[exp.category] || exp.category}
                        </span>
                        {exp.day_number && (
                          <span className="text-[10px] text-[#A89B8D]">Day {exp.day_number}</span>
                        )}
                        {receiptUrl && (
                          <button
                            type="button"
                            onClick={(e) => {
                              e.stopPropagation();
                              setPreviewImgUrl(receiptUrl);
                            }}
                            className="inline-flex items-center gap-0.5 rounded bg-amber-50 px-1.5 py-0.5 text-[10px] font-semibold text-amber-800 hover:bg-amber-100 cursor-pointer"
                          >
                            <Receipt className="h-2.5 w-2.5" />
                            {t("Receipt", "看小票")}
                          </button>
                        )}
                      </div>
                      <div className="mt-0.5 text-[11px] text-[#786D62]">
                        <span>{t(`Paid by ${exp.paid_by}`, `${exp.paid_by} 付`)}</span>
                        <span> · {t(`Split: ${exp.split_between.join(" / ")}`, `${exp.split_between.join(" / ")} 分摊`)}</span>
                        {exp.notes && <span className="text-[#5C4D40]"> · {exp.notes}</span>}
                      </div>
                    </div>
                  </div>

                  <div className="flex items-center gap-2.5 shrink-0">
                    <div className="text-right tabular-nums">
                      <div className="font-bold text-[#2C2621]">
                        {exp.amount.toLocaleString()} {exp.currency}
                      </div>
                    </div>
                    {!isSnapshotMode && (
                      <>
                        <Pencil className="h-3.5 w-3.5 text-[#D4C6B4] group-hover:text-[#2C2621]" />
                        <button
                          onClick={(e) => {
                            e.stopPropagation();
                            void runSafeWrite(async () => {
                              await api.deleteExpense(tripId, exp.id);
                              await onRefresh();
                            });
                          }}
                          className="text-[#D4C6B4] hover:text-[#C96A3B] cursor-pointer"
                          title={t("Delete expense", "删除账单")}
                        >
                          <Trash2 className="h-3.5 w-3.5" />
                        </button>
                      </>
                    )}
                  </div>
                </div>
              );
            })}
            {expenses.length === 0 && pendingOfflineExpenses.length === 0 && (
              <div className="py-10 text-center text-xs text-[#9A8A78]">
                {t(
                  "No expenses yet. Click Log Expense above or snap a receipt for your Agent to OCR.",
                  "暂无消费记录，可点右上角「记一笔」或把小票传进拍照箱让 Agent 识别录入。"
                )}
              </div>
            )}
          </div>
        </div>
      </div>

      {/* Edit Expense Modal */}
      {editingExp && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-[#2C2621]/40 p-4 backdrop-blur-[2px]">
          <form
            onSubmit={handleSaveEditExpense}
            className="w-full max-w-lg space-y-3 rounded-2xl border border-[#E8DFD1] bg-white p-5 shadow-2xl"
          >
            <div className="flex items-center justify-between">
              <h3 className="text-base font-bold text-[#2C2621]">{t("Edit Expense", "编辑账单")}</h3>
              <button
                type="button"
                onClick={() => setEditingExp(null)}
                className="rounded-lg p-1 text-[#A89B8D] hover:bg-[#F3ECE1] cursor-pointer"
              >
                <X className="h-4 w-4" />
              </button>
            </div>

            <div className="grid grid-cols-2 gap-2.5 text-xs">
              <input
                required
                value={editDraft.title}
                onChange={(e) => setEditDraft({ ...editDraft, title: e.target.value })}
                placeholder={t("Expense title", "消费名称")}
                className="col-span-2 rounded-xl border border-[#DFD3C3] bg-[#FBF8F3] px-3 py-2 text-sm font-medium"
              />
              <input
                required
                type="number"
                step="0.01"
                value={editDraft.amount}
                onChange={(e) => syncEditFromRate(e.target.value, editDraft.rateVal, editDraft.rateMode)}
                placeholder={t("Amount", "金额")}
                className="rounded-xl border border-[#DFD3C3] bg-[#FBF8F3] px-3 py-2"
              />
              {editCustomCurrMode ? (
                <div className="flex items-center gap-1 rounded-xl border border-[#C96A3B] bg-[#FBF8F3] px-3 py-2">
                  <input
                    autoFocus
                    required
                    maxLength={3}
                    placeholder={t("3-letter code e.g. VND", "3位币种码 如 VND")}
                    value={editDraft.currency}
                    onChange={(e) => {
                      const nextCurr = e.target.value.toUpperCase().replace(/[^A-Z]/g, "");
                      setEditDraft({
                        ...editDraft,
                        currency: nextCurr,
                        rateMode: defaultRateMode(nextCurr),
                        rateVal: "",
                        convertedBaseVal: "",
                      });
                    }}
                    className="w-full min-w-0 bg-transparent text-xs font-semibold uppercase text-[#2C2621] focus:outline-none"
                  />
                  <button
                    type="button"
                    onClick={() => {
                      const fallback = currencies[0] || baseCurr;
                      setEditCustomCurrMode(false);
                      setEditDraft({
                        ...editDraft,
                        currency: fallback,
                        rateMode: defaultRateMode(fallback),
                        rateVal: "",
                        convertedBaseVal: "",
                      });
                    }}
                    title={t("Back to list", "返回币种列表")}
                    className="shrink-0 text-[#A89B8D] hover:text-[#2C2621] cursor-pointer"
                  >
                    <X className="h-3.5 w-3.5" />
                  </button>
                </div>
              ) : (
                <select
                  value={editDraft.currency}
                  onChange={(e) => {
                    const nextCurr = e.target.value;
                    if (nextCurr === CUSTOM_CURRENCY_SENTINEL) {
                      setEditCustomCurrMode(true);
                      setEditDraft({ ...editDraft, currency: "", rateVal: "", convertedBaseVal: "" });
                      return;
                    }
                    setEditDraft({
                      ...editDraft,
                      currency: nextCurr,
                      rateMode: defaultRateMode(nextCurr),
                      rateVal: "",
                      convertedBaseVal: "",
                    });
                  }}
                  className="rounded-xl border border-[#DFD3C3] bg-[#FBF8F3] px-3 py-2 font-semibold"
                >
                  {Array.from(new Set([...currencies, ...(editDraft.currency ? [editDraft.currency] : [])])).map((c) => (
                    <option key={c} value={c}>
                      {c}
                    </option>
                  ))}
                  <option value={CUSTOM_CURRENCY_SENTINEL}>{t("Other…", "其他币种…")}</option>
                </select>
              )}

              {editDraft.currency.length === 3 && editDraft.currency !== baseCurr && (
                <div className="col-span-2">
                  <DualCurrencyConverter
                    amountStr={editDraft.amount}
                    foreignCurr={editDraft.currency}
                    baseCurr={baseCurr}
                    rateMode={editDraft.rateMode}
                    rateVal={editDraft.rateVal}
                    convertedBaseVal={editDraft.convertedBaseVal}
                    liveRatePer1={fxInfo?.rates_to_base?.[editDraft.currency]}
                    onChangeMode={(nextMode) => {
                      const curR1 = toRatePer1(editDraft.rateVal, editDraft.rateMode);
                      const nextRateStr = curR1 ? formatRateFromPer1(curR1, nextMode) : "";
                      syncEditFromRate(editDraft.amount, nextRateStr, nextMode);
                    }}
                    onChangeRateVal={(val) => syncEditFromRate(editDraft.amount, val, editDraft.rateMode)}
                    onChangeConvertedBaseVal={syncEditFromConverted}
                    onApplyLiveRate={() => {
                      const r1 = fxInfo?.rates_to_base?.[editDraft.currency];
                      if (r1) syncEditFromRate(editDraft.amount, formatRateFromPer1(r1, editDraft.rateMode), editDraft.rateMode);
                    }}
                  />
                </div>
              )}

              <select
                value={editDraft.category}
                onChange={(e) => setEditDraft({ ...editDraft, category: e.target.value })}
                className="rounded-xl border border-[#DFD3C3] bg-[#FBF8F3] px-3 py-2"
              >
                {Object.entries(catLabels).map(([k, v]) => (
                  <option key={k} value={k}>
                    {v}
                  </option>
                ))}
              </select>
              <select
                value={editDraft.day_number}
                onChange={(e) => setEditDraft({ ...editDraft, day_number: Number(e.target.value) })}
                className="rounded-xl border border-[#DFD3C3] bg-[#FBF8F3] px-3 py-2"
              >
                {days.map((d) => (
                  <option key={d.id} value={d.day_number}>
                    Day {d.day_number}
                  </option>
                ))}
              </select>
              <select
                value={editDraft.paid_by}
                onChange={(e) => setEditDraft({ ...editDraft, paid_by: e.target.value })}
                className="rounded-xl border border-[#DFD3C3] bg-[#FBF8F3] px-3 py-2"
              >
                {allMembers.map((m) => (
                  <option key={m} value={m}>
                    {t(`Paid by: ${m}`, `付款人：${m}`)}
                  </option>
                ))}
              </select>
              <label className="inline-flex items-center gap-2 rounded-xl border border-[#E8DFD1] bg-[#FBF8F3] px-3 py-2">
                <input
                  type="checkbox"
                  checked={editDraft.is_booked}
                  onChange={(e) => setEditDraft({ ...editDraft, is_booked: e.target.checked })}
                />
                {t("Paid / Booked", "已实际支付")}
              </label>

              <div className="col-span-2 flex flex-wrap items-center gap-1.5 pt-1">
                <span className="text-[#786D62]">{t("Split with:", "参与分摊：")}</span>
                {allMembers.map((m) => {
                  const active = editDraft.split_between.includes(m);
                  return (
                    <button
                      type="button"
                      key={m}
                      onClick={() =>
                        setEditDraft({
                          ...editDraft,
                          split_between: toggleSplitMember(editDraft.split_between, m),
                        })
                      }
                      className={`rounded-full px-2.5 py-0.5 text-xs font-semibold cursor-pointer ${
                        active ? "bg-[#2C2621] text-white" : "border border-[#DFD3C3] bg-white text-[#786D62]"
                      }`}
                    >
                      {m}
                    </button>
                  );
                })}
              </div>

              <textarea
                rows={3}
                value={editDraft.notes}
                onChange={(e) => setEditDraft({ ...editDraft, notes: e.target.value })}
                placeholder={t("Notes", "备注")}
                className="col-span-2 rounded-xl border border-[#DFD3C3] bg-[#FBF8F3] p-3 text-xs"
              />
            </div>

            <div className="flex justify-end gap-2 pt-1">
              <button
                type="button"
                onClick={() => setEditingExp(null)}
                className="rounded-xl border border-[#E8DFD1] px-4 py-2 text-xs font-medium cursor-pointer"
              >
                {t("Cancel", "取消")}
              </button>
              <button
                type="submit"
                className="rounded-xl bg-[#C96A3B] px-5 py-2 text-xs font-semibold text-white hover:bg-[#B2562A] cursor-pointer"
              >
                {t("Save Changes", "保存修改")}
              </button>
            </div>
          </form>
        </div>
      )}

      {/* Fullscreen Receipt Lightbox */}
      {previewImgUrl && (
        <div
          onClick={() => setPreviewImgUrl(null)}
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/75 p-4"
        >
          {/* eslint-disable-next-line @next/next/no-img-element */}
          <img
            src={previewImgUrl}
            alt={t("Receipt photo", "小票原图")}
            className="max-h-[88vh] max-w-[92vw] rounded-2xl object-contain shadow-2xl"
          />
        </div>
      )}
    </div>
  );
}
