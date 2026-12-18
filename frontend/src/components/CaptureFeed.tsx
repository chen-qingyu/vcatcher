import {
  CircleCheck,
  CircleSlash,
  CircleX,
  DownloadCloud,
  FilePlus2,
  Info,
  Radio,
  RefreshCw,
  Square,
  TriangleAlert,
  type LucideIcon,
} from "lucide-react";
import { useEffect, useRef } from "react";
import { formatClock } from "../lib/format";
import type { CaptureEvent } from "../lib/types";

const EVENT_ICONS: Record<string, LucideIcon> = {
  task: FilePlus2,
  update: RefreshCw,
  "auto-start": DownloadCloud,
  "auto-progress": DownloadCloud,
  "auto-done": CircleCheck,
  "auto-failed": CircleX,
  "auto-skipped": CircleSlash,
  warning: TriangleAlert,
  error: CircleX,
  info: Info,
  done: Square,
};

interface CaptureFeedProps {
  events: CaptureEvent[];
}

export function CaptureFeed({ events }: CaptureFeedProps) {
  const listRef = useRef<HTMLDivElement>(null);
  const latestKey = events.length ? `${events.length}-${events[events.length - 1]?.at}` : "";

  useEffect(() => {
    const list = listRef.current;
    if (list) list.scrollTop = list.scrollHeight;
  }, [latestKey]);

  return (
    <section className="capture-feed" aria-label="捕获动态">
      <header className="feed-header">
        <div className="feed-title">
          <span className="feed-live-icon" aria-hidden="true">
            <Radio size={14} />
          </span>
          <span>捕获动态</span>
          <span className="feed-count">{events.length}</span>
        </div>
        <span className="feed-hint">实时记录</span>
      </header>
      <div className="feed-list" ref={listRef} role="log" aria-label="会话事件">
        {events.length === 0 ? (
          <p className="feed-empty">等待浏览器与会话事件…</p>
        ) : (
          events.map((event, index) => {
            const Icon = EVENT_ICONS[event.kind] ?? Info;
            return (
              <div
                key={`${event.at}-${event.kind}-${index}`}
                className="feed-item"
                data-kind={event.kind}
              >
                <span className="feed-item-icon" aria-hidden="true">
                  <Icon size={14} />
                </span>
                <time dateTime={new Date(event.at * 1000).toISOString()}>{formatClock(event.at)}</time>
                <span className="feed-message">{event.message}</span>
              </div>
            );
          })
        )}
      </div>
    </section>
  );
}
