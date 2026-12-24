import { useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import { ActivityOverlay, AlertOverlay, ChatOverlay } from "./components/TwitchOverlay";
import { alertAudio, alertDesign, playAlertSound, sources, type Alert, type AlertSettings, type Feed, type Source } from "./lib/overlays";
import "./overlay-page.css";

const ALERT_TTL = 90;
// Bounds the memory in a long burst. Whoever already waits is shown; only new arrivals are dropped.
const MAX_QUEUE = 100;

function enqueue(queue: Alert[], events: Alert[]) {
  const arrivals = events.filter(item => !item.test).slice(0, Math.max(0, MAX_QUEUE - queue.length));
  const latestTest = [...events].reverse().find(item => item.test);
  if (!latestTest) return [...queue, ...arrivals];
  const [current, ...pending] = queue;
  return [...(current && !current.test ? [current] : []), latestTest, ...pending.filter(item => !item.test), ...arrivals];
}

// Switching off an event also ends its waiting alerts, for example during a wave of fake follows.
function wanted(settings: AlertSettings, item: Alert) {
  const design = alertDesign(settings, item);
  return item.test ? !!design : !!design?.enabled;
}

function BrowserSource({ source, accessKey }: { source: Source; accessKey: string }) {
  const [feed, setFeed] = useState<Feed | null>(null);
  const [queue, setQueue] = useState<Alert[]>([]);
  const [exiting, setExiting] = useState(false);
  const [now, setNow] = useState(Date.now() / 1000);
  const [offset, setOffset] = useState(0);
  const [outdated, setOutdated] = useState(false);

  useEffect(() => {
    let stopped = false;
    let activeRequest: AbortController | undefined;
    let timer: number | undefined;
    let revision: number | undefined;
    let cursor: number | undefined;
    let build: string | null = null;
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
          headers: { Authorization: `Bearer ${accessKey}` },
        });
        if (stopped) return;
        if (response.status === 404 || response.status === 401) {
          revision = cursor = undefined;
          setFeed(null);
          setQueue([]);
          delay = 15000;
        } else if (response.ok) {
          backoff = 1000;
          const version = response.headers.get("X-Overlay-Version");
          const next: Feed | null = response.status === 204 ? null : await response.json();
          if (stopped) return;
          build ??= version;
          if (version && version !== build) setOutdated(true);
          if (next) {
            if (next.source !== source) return;
            revision = next.revision;
            cursor = next.cursor;
            const localNow = Date.now() / 1000;
            setNow(localNow);
            setOffset(next.server_time - localNow);
            setFeed(next);
            if (!next.settings.enabled) setQueue([]);
            if (next.source === "alerts" && next.settings.enabled) {
              // The age counts on arrival. Long alerts may keep the queue waiting for longer than that.
              const { settings, events, server_time } = next;
              const fresh = events.filter(item => server_time - item.created <= ALERT_TTL);
              setQueue(previous => enqueue(previous.filter(item => wanted(settings, item)), fresh));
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
  }, [source, accessKey]);

  useEffect(() => {
    if (source !== "chat") return;
    const interval = window.setInterval(() => setNow(Date.now() / 1000), 500);
    return () => window.clearInterval(interval);
  }, [source]);

  const active = queue[0];
  useEffect(() => {
    // Finish queued alerts first: a reloaded source does not replay them.
    if (outdated && !active) location.reload();
  }, [outdated, active]);

  const alertConfig = feed?.source === "alerts" && feed.settings.enabled ? feed.settings : null;
  const duration = alertConfig?.duration;

  useEffect(() => {
    setExiting(false);
    if (!active || duration === undefined) return;
    const fade = window.setTimeout(() => setExiting(true), duration * 1000 - 220);
    const remove = window.setTimeout(() => setQueue(previous => previous.slice(1)), duration * 1000);
    return () => { window.clearTimeout(fade); window.clearTimeout(remove); };
  }, [active, duration]);

  useEffect(() => {
    if (!active || !alertConfig) return;
    const design = alertDesign(alertConfig, active);
    const audio = active.test_audio ?? (design ? alertAudio(alertConfig, design) : undefined);
    if (!audio) return;
    const controller = new AbortController();
    void playAlertSound(audio, alertConfig.duration, controller.signal, accessKey).catch(() => {
      if (active.test && !controller.signal.aborted) console.warn("Yami konnte den Testton der OBS-Quelle nicht abspielen.");
    });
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

function OverlayEntry() {
  const [hash, setHash] = useState(location.hash);
  useEffect(() => {
    const update = () => setHash(location.hash);
    window.addEventListener("hashchange", update);
    return () => window.removeEventListener("hashchange", update);
  }, []);
  const fragment = new URLSearchParams(hash.slice(1));
  const source = sources.find(item => item === fragment.get("source"));
  const accessKey = fragment.get("key");
  if (!source || !accessKey || !/^[a-zA-Z0-9_-]{43}$/.test(accessKey)) return null;
  return <BrowserSource key={hash} source={source} accessKey={accessKey} />;
}

createRoot(document.getElementById("overlay")!).render(<OverlayEntry />);
