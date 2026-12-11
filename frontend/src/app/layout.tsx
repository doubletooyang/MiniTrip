import type { Metadata, Viewport } from "next";
import "./globals.css";
import ServiceWorkerRegistrar from "@/components/ServiceWorkerRegistrar";

const basePath = (process.env.NEXT_PUBLIC_BASE_PATH || "").replace(/\/$/, "");

export const metadata: Metadata = {
  title: "MiniTrip",
  description: "Itinerary, maps, multi-platform price monitor & multi-currency AA ledger",
  manifest: `${basePath}/manifest.json`,
  appleWebApp: {
    capable: true,
    title: "MiniTrip",
    statusBarStyle: "default",
  },
  icons: {
    icon: [
      { url: `${basePath}/icon-192.png`, sizes: "192x192", type: "image/png" },
      { url: `${basePath}/icon.svg`, type: "image/svg+xml" },
    ],
    apple: [{ url: `${basePath}/apple-touch-icon.png`, sizes: "180x180", type: "image/png" }],
  },
};

export const viewport: Viewport = {
  themeColor: "#FBF8F3",
  width: "device-width",
  initialScale: 1,
  viewportFit: "cover",
};

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  return (
    <html lang="en">
      <body className="min-h-screen bg-[#FBF8F3] text-[#2C2621] antialiased selection:bg-[#C96A3B]/20 selection:text-[#9A4720]">
        <ServiceWorkerRegistrar />
        {children}
      </body>
    </html>
  );
}
