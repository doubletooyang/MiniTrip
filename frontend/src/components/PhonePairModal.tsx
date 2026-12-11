"use client";

import React, { useCallback, useEffect, useState } from "react";
import { Check, Copy, RefreshCw, Smartphone, Terminal, X } from "lucide-react";
import { api } from "@/lib/api";
import { tr, useAppLang } from "@/lib/i18n";

interface Props {
  open: boolean;
  onClose: () => void;
}

interface PairState {
  pair_url: string;
  lan_url: string;
  lan_ip: string | null;
  lan_enabled: boolean;
  expires_in: number;
}

export default function PhonePairModal({ open, onClose }: Props) {
  const lang = useAppLang();
  const t = (en: string, zh: string) => tr(lang, en, zh);
  const [pair, setPair] = useState<PairState | null>(null);
  const [qrDataUrl, setQrDataUrl] = useState<string | null>(null);
  const [remainingSec, setRemainingSec] = useState<number>(0);
  const [loading, setLoading] = useState<boolean>(false);
  const [error, setError] = useState<string | null>(null);
  const [copied, setCopied] = useState<boolean>(false);

  const generatePair = useCallback(async () => {
    setLoading(true);
    setError(null);
    setCopied(false);
    try {
      const res = await api.createPhonePair();
      setPair(res);
      setRemainingSec(res.expires_in);
      if (res.lan_enabled) {
        const QRCode = await import("qrcode");
        const dataUrl = await QRCode.toDataURL(res.pair_url, {
          width: 224,
          margin: 2,
          color: { dark: "#2C2621", light: "#FFFFFF" },
        });
        setQrDataUrl(dataUrl);
      } else {
        setQrDataUrl(null);
      }
    } catch (err) {
      setError((err as Error).message || t("Failed to generate pairing QR code", "生成配对二维码失败"));
    } finally {
      setLoading(false);
    }
  }, [lang]);

  useEffect(() => {
    if (!open) return;
    void generatePair();
  }, [open, generatePair]);

  useEffect(() => {
    if (!open || remainingSec <= 0) return;
    const timer = setInterval(() => {
      setRemainingSec((s) => (s > 0 ? s - 1 : 0));
    }, 1000);
    return () => clearInterval(timer);
  }, [open, remainingSec]);

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, onClose]);

  if (!open) return null;

  const mins = String(Math.floor(remainingSec / 60)).padStart(2, "0");
  const secs = String(remainingSec % 60).padStart(2, "0");
  const expired = Boolean(pair?.lan_enabled && remainingSec <= 0);

  const handleCopy = async () => {
    if (!pair?.pair_url) return;
    try {
      await navigator.clipboard.writeText(pair.pair_url);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch {
      setError(t("Copy failed—please copy the link manually.", "复制失败，请手动选中链接复制"));
    }
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/35 p-4 backdrop-blur-[1px]"
      onClick={onClose}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-label={t("Open MiniTrip on Phone", "在手机上打开 MiniTrip")}
        className="w-full max-w-sm rounded-2xl border border-[#E8DFD1] bg-[#FDFBF7] p-5 shadow-xl"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-center justify-between gap-2">
          <div className="flex items-center gap-2 text-sm font-bold text-[#2C2621]">
            <Smartphone className="h-4 w-4 text-[#C96A3B]" />
            {t("Open on Phone", "在手机上打开")}
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label={t("Close", "关闭弹窗")}
            className="rounded-lg p-1 text-[#9A8A78] hover:bg-[#EFE7DB] hover:text-[#2C2621] cursor-pointer"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        {loading && (
          <div className="py-12 text-center text-xs text-[#786D62]">
            {t("Generating one-time pairing QR code…", "正在生成一次性配对二维码…")}
          </div>
        )}

        {error && !loading && (
          <div className="mt-4 rounded-xl border border-[#E7C2B0] bg-[#FDF0E9] p-3 text-xs text-[#9A4720]">
            {error}
          </div>
        )}

        {!loading && pair && !pair.lan_enabled && (
          <div className="mt-4 space-y-3">
            <div className="rounded-xl border border-[#E8DFD1] bg-white p-4 text-xs leading-relaxed text-[#5C4D40]">
              <div className="font-bold text-[#2C2621]">
                {t("Listening on localhost only (127.0.0.1)", "当前仅监听本机（127.0.0.1）")}
              </div>
              <p className="mt-1.5 text-[#786D62]">
                {t(
                  "To avoid exposing your server on public Wi-Fi, MiniTrip binds to localhost by default. Restart with LAN mode to pair a phone on the same Wi-Fi:",
                  "为了防止在酒店/咖啡馆 Wi-Fi 暴露服务，MiniTrip 默认只允许本机电脑访问。需要手机同一 Wi-Fi 扫码查看行程或拍小票时，请用下面命令重启即可："
                )}
              </p>
              <div className="mt-2.5 flex items-center gap-1.5 rounded-lg bg-[#2C2621] px-3 py-2 font-mono text-[11px] text-[#FAF6F0]">
                <Terminal className="h-3.5 w-3.5 shrink-0 text-[#E5B89B]" />
                <code>.\start.ps1 -Lan</code>
              </div>
              <p className="mt-2 text-[11px] text-[#786D62]">
                {t(
                  "Desktop stays passwordless, and your phone stays paired for 30 days after one QR scan.",
                  "开启后电脑端依然免登录直连，手机扫一次码即可记住 30 天，全程无需输入口令。"
                )}
              </p>
            </div>
          </div>
        )}

        {!loading && pair && pair.lan_enabled && (
          <div className="mt-4 flex flex-col items-center">
            <p className="text-center text-xs leading-relaxed text-[#786D62]">
              {t(
                "Connect your phone to the same Wi-Fi and scan with your camera for 30-day passwordless access (single-use QR).",
                "手机连接同一 Wi-Fi 后用相机扫码，自动免密登录并记住 30 天（单次有效，扫完即作废）。"
              )}
            </p>

            <div className="relative mt-4 rounded-2xl border border-[#E8DFD1] bg-white p-3 shadow-xs">
              {qrDataUrl && (
                // eslint-disable-next-line @next/next/no-img-element
                <img
                  src={qrDataUrl}
                  alt={t("MiniTrip phone pairing QR code", "MiniTrip 手机配对二维码")}
                  className={`h-52 w-52 rounded-lg transition ${expired ? "opacity-20 blur-[2px]" : ""}`}
                />
              )}
              {expired && (
                <div className="absolute inset-0 flex flex-col items-center justify-center gap-2">
                  <span className="rounded-full bg-[#2C2621] px-3 py-1 text-xs font-semibold text-white">
                    {t("QR Expired", "二维码已过期")}
                  </span>
                  <button
                    type="button"
                    onClick={generatePair}
                    className="inline-flex items-center gap-1 rounded-xl bg-[#C96A3B] px-3 py-1.5 text-xs font-semibold text-white hover:bg-[#B2562A] cursor-pointer"
                  >
                    <RefreshCw className="h-3.5 w-3.5" />
                    {t("Regenerate", "重新生成")}
                  </button>
                </div>
              )}
            </div>

            <div className="mt-3 flex items-center gap-2 text-[11px] text-[#786D62]">
              <span className="tabular-nums">
                {expired ? t("Expired", "已过期") : t(`Expires in ${mins}:${secs}`, `有效倒计时 ${mins}:${secs}`)}
              </span>
              <span>·</span>
              <span className="font-mono">{pair.lan_url.replace(/^https?:\/\//, "")}</span>
            </div>

            <div className="mt-4 flex w-full items-center gap-2">
              <button
                type="button"
                onClick={handleCopy}
                disabled={expired}
                className="flex-1 inline-flex items-center justify-center gap-1.5 rounded-xl border border-[#E8DFD1] bg-white px-3 py-2 text-xs font-semibold text-[#2C2621] hover:bg-[#F3ECE1] disabled:opacity-45 cursor-pointer"
              >
                {copied ? <Check className="h-3.5 w-3.5 text-[#2F6F5E]" /> : <Copy className="h-3.5 w-3.5" />}
                {copied ? t("One-time link copied", "已复制一次性链接") : t("Copy One-Time Link", "复制一次性链接")}
              </button>
              <button
                type="button"
                onClick={generatePair}
                className="inline-flex items-center justify-center gap-1 rounded-xl border border-[#E8DFD1] bg-white px-3 py-2 text-xs font-semibold text-[#6B5F54] hover:bg-[#F3ECE1] cursor-pointer"
                title={t("Refresh QR", "刷新二维码")}
              >
                <RefreshCw className="h-3.5 w-3.5" />
                {t("Refresh", "刷新")}
              </button>
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
