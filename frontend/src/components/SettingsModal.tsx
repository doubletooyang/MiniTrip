"use client";

import React, { useEffect, useState } from "react";
import { X, Bell, Send, Trash2, Plus } from "lucide-react";
import { api, ChannelTemplate, NotificationChannel } from "@/lib/api";
import { tr, useAppLang } from "@/lib/i18n";

const EN_CHANNEL_COPY: Record<string, { label: string; hint: string }> = {
  wecom: {
    label: "WeCom Webhook Bot",
    hint: "Paste the key or full webhook URL from your WeCom group bot.",
  },
  serverchan: {
    label: "WeChat Push (via ServerChan)",
    hint: "Paste your ServerChan SendKey to relay alerts to personal WeChat.",
  },
  wxpusher: {
    label: "WeChat Push (via WxPusher)",
    hint: "Enter your WxPusher AppToken and UID to deliver alerts to personal WeChat.",
  },
  bark: {
    label: "iPhone Push (Bark App)",
    hint: "Install free open-source Bark from the App Store and paste your device key for instant iOS alerts.",
  },
  telegram: {
    label: "Telegram Bot",
    hint: "Enter your Bot Token from @BotFather and your Chat ID.",
  },
  email: {
    label: "Email (SMTP)",
    hint: "Enter sender email, SMTP app password, and optional recipient address.",
  },
  custom_apprise: {
    label: "Discord / Slack / Feishu / Custom Apprise URL",
    hint: "Supports 100+ services via Apprise URLs (install `uv sync --extra notify-extra` for non-core schemes).",
  },
};

interface Props {
  open: boolean;
  onClose: () => void;
}

function buildAppriseUrlFromFields(
  channelType: string,
  field1: string,
  field2: string,
  field3: string
): string {
  const f1 = field1.trim();
  const f2 = field2.trim();
  const f3 = field3.trim();
  if (f1.includes("://")) return f1;

  switch (channelType) {
    case "wecom": {
      const key = f1.includes("key=") ? f1.split("key=")[1].split("&")[0] : f1;
      return `wecom://${key}`;
    }
    case "serverchan":
      return `schan://${f1}`;
    case "wxpusher":
      return `wxpusher://${f1}/${f2}`;
    case "bark": {
      const cleanKey = f1.replace(/^https?:\/\/[^/]+\//i, "").replace(/\/.*$/, "");
      return `bark://${cleanKey}@api.day.app`;
    }
    case "telegram":
      return `tgram://${f1}/${f2}`;
    case "email": {
      const user = f1;
      const pass = f2;
      const to = f3 || f1;
      const domain = user.split("@")[1]?.toLowerCase() || "gmail.com";
      const smtpHost = domain.includes("qq.com")
        ? "smtp.qq.com"
        : domain.includes("163.com")
        ? "smtp.163.com"
        : domain.includes("outlook") || domain.includes("hotmail")
        ? "smtp-mail.outlook.com"
        : `smtp.${domain}`;
      return `mailtos://${encodeURIComponent(user)}:${encodeURIComponent(pass)}@${smtpHost}?to=${encodeURIComponent(to)}`;
    }
    default:
      return f1;
  }
}

export default function SettingsModal({ open, onClose }: Props) {
  const lang = useAppLang();
  const t = (en: string, zh: string) => tr(lang, en, zh);
  const [templates, setTemplates] = useState<ChannelTemplate[]>([]);
  const [channels, setChannels] = useState<NotificationChannel[]>([]);
  const [testMsg, setTestMsg] = useState<string | null>(null);

  const [name, setName] = useState("");
  const [channelType, setChannelType] = useState(lang === "zh" ? "wecom" : "bark");
  const [field1, setField1] = useState("");
  const [field2, setField2] = useState("");
  const [field3, setField3] = useState("");
  const [notifyDrop, setNotifyDrop] = useState(true);
  const [notifyBug, setNotifyBug] = useState(true);
  const [notifyVerify, setNotifyVerify] = useState(true);

  const loadAll = async () => {
    const [tmpl, chs] = await Promise.all([
      api.listChannelTemplates(),
      api.listChannels(),
    ]);
    setTemplates(tmpl.templates);
    setChannels(chs);
  };

  useEffect(() => {
    if (open) {
      loadAll().catch(() => {});
    }
  }, [open]);

  if (!open) return null;

  const handleAddChannel = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!field1.trim()) return;
    const appriseUrl = buildAppriseUrlFromFields(channelType, field1, field2, field3);
    const tmpl = templates.find((item) => item.channel_type === channelType);
    const label =
      name.trim() ||
      (lang === "zh" ? tmpl?.label.split("（")[0] : EN_CHANNEL_COPY[channelType]?.label) ||
      channelType;
    setTestMsg(null);
    try {
      await api.createChannel({
        name: label,
        channel_type: channelType,
        apprise_url: appriseUrl,
        notify_on_drop: notifyDrop,
        notify_on_bug_deal: notifyBug,
        notify_on_verification: notifyVerify,
      });
      setName("");
      setField1("");
      setField2("");
      setField3("");
      await loadAll();
    } catch (err) {
      setTestMsg(`⚠️ ${err instanceof Error ? err.message : t("Failed to save notification channel", "保存通知渠道失败")}`);
    }
  };

  const handleTest = async (id: number) => {
    setTestMsg(t("Sending test alert…", "正在发送测试通知..."));
    try {
      const res = await api.testChannel(id);
      setTestMsg(`${res.success ? "✅" : "⚠️"} ${res.message}`);
    } catch (err) {
      setTestMsg(`⚠️ ${err instanceof Error ? err.message : t("Failed to send test alert", "发送测试通知失败")}`);
    }
  };

  const selectedTemplate = templates.find((item) => item.channel_type === channelType);
  const selectedHint =
    lang === "zh"
      ? selectedTemplate?.hint
      : EN_CHANNEL_COPY[channelType]?.hint || selectedTemplate?.hint;

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-[#2C2621]/40 p-4 backdrop-blur-[2px]">
      <div className="flex max-h-[88vh] w-full max-w-2xl flex-col overflow-hidden rounded-2xl border border-[#E8DFD1] bg-[#FBF8F3] shadow-2xl">
        <div className="flex items-center justify-between border-b border-[#E8DFD1] bg-white px-5 py-4">
          <div className="flex items-center gap-2 text-sm font-bold text-[#2C2621]">
            <Bell className="h-4 w-4 text-[#2F6F5E]" />
            {t("Push Alerts", "消息通知")}
          </div>
          <button
            onClick={onClose}
            className="rounded-lg p-1.5 text-[#786D62] hover:bg-[#F3ECE1] cursor-pointer"
          >
            <X className="h-5 w-5" />
          </button>
        </div>

        <div className="flex-1 overflow-y-auto p-5 space-y-4">
          <div className="rounded-xl border border-[#E8DFD1] bg-white p-4">
            <h4 className="text-sm font-bold text-[#2C2621]">
              {t("Add High-Priority Push Channel", "添加高优先级通知方式")}
            </h4>
            <p className="mt-0.5 text-xs text-[#786D62]">
              {t(
                "Major drops, target hits, and slot openings push immediately; minor fluctuations surface naturally in Agent chat. You can also send your token directly to your Agent.",
                "大降价、跌破目标价或放位时会第一时间直推；小幅变动交由你的 Agent 择机轻提示。也可以直接把密钥发给 Agent 让它帮你配好。"
              )}
            </p>
            <form onSubmit={handleAddChannel} className="mt-3 grid grid-cols-1 gap-2.5 sm:grid-cols-2">
              <select
                value={channelType}
                onChange={(e) => {
                  setChannelType(e.target.value);
                  setField1("");
                  setField2("");
                  setField3("");
                }}
                className="sm:col-span-2 rounded-lg border border-[#DFD3C3] bg-[#FBF8F3] px-3 py-2 text-xs font-medium"
              >
                {templates.map((item) => (
                  <option key={item.channel_type} value={item.channel_type}>
                    {lang === "zh"
                      ? item.label
                      : EN_CHANNEL_COPY[item.channel_type]?.label || item.label}
                  </option>
                ))}
              </select>

              <input
                placeholder={t("Label (optional, e.g. My iPhone)", "备注名（可选，如 我的微信）")}
                value={name}
                onChange={(e) => setName(e.target.value)}
                className="rounded-lg border border-[#DFD3C3] bg-[#FBF8F3] px-3 py-2 text-xs"
              />

              {channelType === "wecom" && (
                <input
                  required
                  placeholder={t("WeCom bot webhook URL or key", "粘贴企业微信机器人 Webhook 链接或 key")}
                  value={field1}
                  onChange={(e) => setField1(e.target.value)}
                  className="rounded-lg border border-[#DFD3C3] bg-[#FBF8F3] px-3 py-2 text-xs"
                />
              )}

              {channelType === "serverchan" && (
                <input
                  required
                  placeholder={t("ServerChan SendKey", "填入 Server酱 SendKey")}
                  value={field1}
                  onChange={(e) => setField1(e.target.value)}
                  className="rounded-lg border border-[#DFD3C3] bg-[#FBF8F3] px-3 py-2 text-xs"
                />
              )}

              {channelType === "wxpusher" && (
                <>
                  <input
                    required
                    placeholder="WxPusher AppToken"
                    value={field1}
                    onChange={(e) => setField1(e.target.value)}
                    className="rounded-lg border border-[#DFD3C3] bg-[#FBF8F3] px-3 py-2 text-xs"
                  />
                  <input
                    required
                    placeholder={t("Your WeChat UID (UID_xxxx)", "你的微信 UID（UID_xxxx）")}
                    value={field2}
                    onChange={(e) => setField2(e.target.value)}
                    className="sm:col-span-2 rounded-lg border border-[#DFD3C3] bg-[#FBF8F3] px-3 py-2 text-xs"
                  />
                </>
              )}

              {channelType === "bark" && (
                <input
                  required
                  placeholder={t("Paste Bark device key", "粘贴 Bark App 里的设备码（Key）")}
                  value={field1}
                  onChange={(e) => setField1(e.target.value)}
                  className="rounded-lg border border-[#DFD3C3] bg-[#FBF8F3] px-3 py-2 text-xs"
                />
              )}

              {channelType === "telegram" && (
                <>
                  <input
                    required
                    placeholder="Bot Token"
                    value={field1}
                    onChange={(e) => setField1(e.target.value)}
                    className="rounded-lg border border-[#DFD3C3] bg-[#FBF8F3] px-3 py-2 text-xs"
                  />
                  <input
                    required
                    placeholder={t("Your Chat ID", "你的 Chat ID")}
                    value={field2}
                    onChange={(e) => setField2(e.target.value)}
                    className="sm:col-span-2 rounded-lg border border-[#DFD3C3] bg-[#FBF8F3] px-3 py-2 text-xs"
                  />
                </>
              )}

              {channelType === "email" && (
                <>
                  <input
                    required
                    type="email"
                    placeholder={t("Sender email (e.g. you@gmail.com)", "发件邮箱（如 xxx@qq.com）")}
                    value={field1}
                    onChange={(e) => setField1(e.target.value)}
                    className="rounded-lg border border-[#DFD3C3] bg-[#FBF8F3] px-3 py-2 text-xs"
                  />
                  <input
                    required
                    type="password"
                    placeholder={t("SMTP app password", "邮箱 SMTP 授权码")}
                    value={field2}
                    onChange={(e) => setField2(e.target.value)}
                    className="rounded-lg border border-[#DFD3C3] bg-[#FBF8F3] px-3 py-2 text-xs"
                  />
                  <input
                    type="email"
                    placeholder={t("Recipient email (blank = self)", "收件邮箱（留空则发给自己）")}
                    value={field3}
                    onChange={(e) => setField3(e.target.value)}
                    className="rounded-lg border border-[#DFD3C3] bg-[#FBF8F3] px-3 py-2 text-xs"
                  />
                </>
              )}

              {channelType === "custom_apprise" && (
                <input
                  required
                  placeholder={t("Paste Apprise URL or webhook", "粘贴推送 Webhook 或推送地址")}
                  value={field1}
                  onChange={(e) => setField1(e.target.value)}
                  className="rounded-lg border border-[#DFD3C3] bg-[#FBF8F3] px-3 py-2 text-xs"
                />
              )}

              {selectedHint && (
                <p className="sm:col-span-2 text-[11px] leading-relaxed text-[#786D62]">
                  {t("Tip: ", "说明：")}
                  {selectedHint}
                </p>
              )}

              <div className="sm:col-span-2 flex flex-wrap items-center justify-between gap-2 pt-1">
                <div className="flex flex-wrap gap-3 text-xs text-[#4F453D]">
                  <label className="inline-flex items-center gap-1">
                    <input
                      type="checkbox"
                      checked={notifyDrop}
                      onChange={(e) => setNotifyDrop(e.target.checked)}
                    />
                    {t("Drops / Slot Alerts", "大降价 / 放位提醒")}
                  </label>
                  <label className="inline-flex items-center gap-1">
                    <input
                      type="checkbox"
                      checked={notifyBug}
                      onChange={(e) => setNotifyBug(e.target.checked)}
                    />
                    {t("Bug Deals", "Bug 价强提醒")}
                  </label>
                  <label className="inline-flex items-center gap-1">
                    <input
                      type="checkbox"
                      checked={notifyVerify}
                      onChange={(e) => setNotifyVerify(e.target.checked)}
                    />
                    {t("Verification Needed", "需人工验证提醒")}
                  </label>
                </div>
                <button
                  type="submit"
                  className="inline-flex items-center gap-1 rounded-lg bg-[#C96A3B] px-3.5 py-2 text-xs font-semibold text-white hover:bg-[#B2562A] cursor-pointer"
                >
                  <Plus className="h-3.5 w-3.5" />
                  {t("Save Channel", "保存通道")}
                </button>
              </div>
            </form>
          </div>

          {testMsg && (
            <div className="rounded-xl border border-[#E8DFD1] bg-white px-3.5 py-2 text-xs text-[#2C2621]">
              {testMsg}
            </div>
          )}

          <div className="space-y-2">
            {channels.map((ch) => (
              <div
                key={ch.id}
                className="flex items-center justify-between gap-3 rounded-xl border border-[#E8DFD1] bg-white p-3.5 text-xs"
              >
                <div className="min-w-0">
                  <div className="font-bold text-[#2C2621]">
                    {ch.name}{" "}
                    <span className="ml-1 rounded bg-[#F3ECE1] px-1.5 py-0.5 font-normal text-[#5C4D40]">
                      {ch.channel_type}
                    </span>
                  </div>
                </div>
                <div className="flex items-center gap-2 shrink-0">
                  <button
                    onClick={() => handleTest(ch.id)}
                    className="inline-flex items-center gap-1 rounded-lg border border-[#E8DFD1] bg-[#FBF8F3] px-2.5 py-1.5 font-medium hover:bg-[#F3ECE1] cursor-pointer"
                  >
                    <Send className="h-3 w-3" />
                    {t("Test", "测试发送")}
                  </button>
                  <button
                    onClick={async () => {
                      await api.deleteChannel(ch.id);
                      await loadAll();
                    }}
                    className="text-[#B0A496] hover:text-[#C96A3B] cursor-pointer"
                    title={t("Delete channel", "删除通道")}
                  >
                    <Trash2 className="h-4 w-4" />
                  </button>
                </div>
              </div>
            ))}
            {channels.length === 0 && (
              <p className="rounded-xl border border-dashed border-[#DFD3C3] bg-white p-6 text-center text-xs text-[#786D62]">
                {t(
                  "No push channels configured yet. Add one to receive instant drop and slot alerts.",
                  "尚未添加通知方式（配置后大降价与放位将自动推到你的微信 / iPhone / 邮箱）。"
                )}
              </p>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}
