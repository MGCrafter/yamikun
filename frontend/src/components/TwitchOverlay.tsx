import type { CSSProperties, ReactNode } from "react";
import { alertDesign, events, type ActivitySettings, type Alert, type AlertDesign, type AlertSettings, type Appearance, type Chat, type ChatSettings } from "../lib/overlays";
import "./twitch-overlay.css";

const formatNumber = new Intl.NumberFormat("de-DE");
const safeImage = (image: string) => {
  try {
    const url = new URL(image);
    return url.protocol === "https:" && !url.username && !url.password ? url.href : "";
  } catch {
    return "";
  }
};

function Frame({ settings, children }: { settings: Appearance; children: ReactNode }) {
  const style = {
    "--ov-accent": settings.accent,
    "--ov-text": settings.text_color,
    "--ov-background": `${settings.background}${Math.round(settings.opacity * 2.55).toString(16).padStart(2, "0")}`,
    "--ov-radius": `${settings.radius}px`,
    fontSize: settings.font_size,
  } as CSSProperties;
  return <div className="ov-frame" data-position={settings.position} data-font={settings.font} data-animation={settings.animation} style={style}>{children}</div>;
}

export function AlertOverlay({ value, settings, previewDesign, animate = true, exiting = false }: {
  value: Alert | null; settings: AlertSettings; previewDesign?: AlertDesign; animate?: boolean; exiting?: boolean;
}) {
  if (!value) return null;
  const meta = events[value.kind];
  const design = previewDesign ?? alertDesign(settings, value);
  if (!design) return null;
  const text = design.title.replace(/\{(name|amount|reward)\}/g, (_, field: string) => {
    if (field === "name") return value.name;
    if (field === "amount") return formatNumber.format(value.amount);
    return value.kind === "reward" ? value.reward : "";
  });
  const image = safeImage(design.image);
  return (
    <Frame settings={settings}>
      <div key={value.id} className={`ov-alert ov-fill${animate ? " ov-enter" : ""}${exiting ? " ov-exit" : ""}`}>
        <span className="ov-alert-emblem" aria-hidden="true">
          {meta.symbol}
          {image && <img key={image} src={image} referrerPolicy="no-referrer" alt="" onError={e => { e.currentTarget.hidden = true; }} />}
        </span>
        <div className="ov-alert-copy">
          <div className="ov-event-label">{value.test ? "Test · " : ""}{meta.label}</div>
          <div className="ov-alert-title">{text}</div>
        </div>
      </div>
    </Frame>
  );
}

export function ChatOverlay({ messages, settings }: { messages: Chat[]; settings: ChatSettings }) {
  return (
    <Frame settings={settings}>
      <div className="ov-chat" data-layout={settings.message_layout}>
        {/* Newest first: the reversed column hides older messages that no longer fit completely. */}
        {messages.slice(-settings.limit).reverse().map(message => (
          <div key={message.id} className="ov-chat-row">
            <div className="ov-chat-message ov-fill ov-enter">
              <span className="ov-chat-author">
                {settings.show_badges && message.badges?.map((badge, index) => (
                  <img key={`${index}:${badge.url}`} className="ov-chat-badge" src={badge.url} referrerPolicy="no-referrer" alt={badge.title}
                    onError={event => { event.currentTarget.hidden = true; }} />
                ))}
                <strong style={settings.name_colors && message.color ? { color: message.color } : undefined}>{message.name}</strong>
              </span>
              {settings.message_layout !== "block" && " "}
              <span className="ov-chat-text">
                {message.parts.map((part, index) => part.emote ?
                  <img key={index} className="ov-emote" src={`https://static-cdn.jtvnw.net/emoticons/v2/${part.emote}/static/dark/2.0`} referrerPolicy="no-referrer" alt={part.text} /> :
                  <span key={index}>{part.text}</span>)}
              </span>
            </div>
          </div>
        ))}
      </div>
    </Frame>
  );
}

export function ActivityOverlay({ items, settings }: { items: Alert[]; settings: ActivitySettings }) {
  if (!items.length) return null;
  return (
    <Frame settings={settings}>
      <div className="ov-activity ov-fill">
        {items.slice(0, settings.limit).map(item => (
          <div key={item.id} className="ov-activity-row ov-enter">
            <span className="ov-activity-symbol" aria-hidden="true">{events[item.kind].symbol}</span>
            <div className="ov-activity-copy"><div className="ov-event-label">{events[item.kind].label}</div><strong>{item.name}</strong></div>
            {item.amount > 1 && <span className="ov-activity-amount">{formatNumber.format(item.amount)}</span>}
          </div>
        ))}
      </div>
    </Frame>
  );
}
