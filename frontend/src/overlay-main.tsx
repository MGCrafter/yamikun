import { useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import { ActivityOverlay, AlertOverlay, ChatOverlay } from "./components/TwitchOverlay";
import { alertDesign, playAlertSound, sources, type Alert, type Feed } from "./lib/overlays";
import "./overlay-page.css";

const fragment = new URLSearchParams(location.hash.slice(1));
const source = sources.find(item => item === fragment.get("source"));
const key = fragment.get("key") ?? "";

function BrowserSource() {
  const [feed, setFeed] = useState<Feed | null>(null);
  const [queue, setQueue] = useState<Alert[]>([]);
  const [exiting, setExiting] = useState(false);
  const [now, setNow] = useState(Date.now() / 1000);
  const [offset, setOffset] = useState(0);

  useEffect(() => {
    if (!source || !/^[a-zA-Z0-9_-]{43}$/.test(key)) return;
    let stopped = false;
    let activeRequest: AbortController | undefined;
    let timer: number | undefined;
    let revision: number | undefined;
    let cursor: number | undefined;
    let backoff = 1000;
    async function read() {
      const controller = new AbortController();
      activeRequest = controller;
      const timeout = window.setTimeout(() => controller.abort(), 25000);
      let delay = 800;
      try {
        const params = new URLSearchParams();
        if (revision !== undefined) params.set("revision", String(revision));
        if (cursor !== undefined) params.set("cursor", String(cursor));
        const response = await fetch(`/api/overlay/feed?${params}`, {
          signal: controller.signal, credentials: "omit", cache: "no-store",
          headers: { Authorization: `Bearer ${key}` },
        });
        if (stopped) return;
        if (response.status === 404 || response.status === 401) {
          revision = cursor = undefined;
          setFeed(null);
          setQueue([]);
          delay = 15000;
        } else if (response.ok) {
          backoff = 1000;
          if (response.status !== 204) {
            const next: Feed = await response.json();
            if (stopped || next.source !== source) return;
            revision = next.revision;
            cursor = next.cursor;
            const localNow = Date.now() / 1000;
            setNow(localNow);
            setOffset(next.server_time - localNow);
            setFeed(next);
            if (!next.settings.enabled) setQueue([]);
            if (next.source === "alerts" && next.settings.enabled && next.events.length) {
              setQueue(previous => {
                const [current, ...pending] = previous;
                return [...(current ? [current] : []), ...[...pending, ...next.events].slice(-10)];
              });
            }
          }
        } else {
          const retryAfter = Number(response.headers.get("Retry-After"));
          delay = Math.max(backoff, Number.isFinite(retryAfter) ? retryAfter * 1000 : 0);
          backoff = Math.min(backoff * 2, 15000);
        }
      } catch {
        delay = backoff;
        backoff = Math.min(backoff * 2, 15000);
      } finally {
        window.clearTimeout(timeout);
        if (!stopped) timer = window.setTimeout(read, delay);
      }
    }
    void read();
    return () => { stopped = true; activeRequest?.abort(); window.clearTimeout(timer); };
  }, []);

  useEffect(() => {
    if (source !== "chat") return;
    const interval = window.setInterval(() => setNow(Date.now() / 1000), 500);
    return () => window.clearInterval(interval);
  }, []);

  const active = queue[0];
  const alertConfig = feed?.source === "alerts" && feed.settings.enabled ? feed.settings : null;
  const duration = alertConfig?.duration;

  useEffect(() => {
    setExiting(false);
    if (!active || duration === undefined) return;
    if (Date.now() / 1000 + offset - active.created > 90) {
      setQueue(previous => previous.slice(1));
      return;
    }
    const fade = window.setTimeout(() => setExiting(true), duration * 1000 - 220);
    const remove = window.setTimeout(() => setQueue(previous => previous.slice(1)), duration * 1000);
    return () => { window.clearTimeout(fade); window.clearTimeout(remove); };
    // Offset is sampled when each alert begins. Feed updates must not restart its timer.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [active, duration]);

  useEffect(() => {
    if (!active || !alertConfig || Date.now() / 1000 + offset - active.created > 90) return;
    const design = alertDesign(alertConfig, active);
    if (!design) return;
    const controller = new AbortController();
    void playAlertSound(alertConfig, design, controller.signal, key).catch(() => undefined);
    return () => controller.abort();
    // Audio settings are sampled once for each queued alert.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [active]);

  if (!feed?.settings.enabled) return null;
  if (feed.source === "chat") {
    return <ChatOverlay settings={feed.settings} messages={feed.events.filter(item => item.created > now + offset - feed.settings.duration)} />;
  }
  if (feed.source === "activity") return <ActivityOverlay settings={feed.settings} items={feed.events} />;
  return <AlertOverlay settings={feed.settings} value={active ?? null} exiting={exiting} />;
}

createRoot(document.getElementById("overlay")!).render(<BrowserSource />);
