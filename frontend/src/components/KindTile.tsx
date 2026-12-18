import {
  Clapperboard,
  File,
  FileQuestion,
  FileVideo,
  FileVideo2,
  Film,
  Music2,
  RadioTower,
  Video,
  type LucideIcon,
} from "lucide-react";
import { KIND_LABELS } from "../lib/format";
import type { MediaKind } from "../lib/types";

const KIND_ICONS: Record<MediaKind, LucideIcon> = {
  hls: RadioTower,
  dash: Clapperboard,
  mp4: Film,
  webm: Video,
  flv: FileVideo2,
  ts: FileVideo,
  audio: Music2,
  blob: FileQuestion,
  other: File,
};

export function KindTile({ kind, large = false }: { kind: MediaKind; large?: boolean }) {
  const Icon = KIND_ICONS[kind] ?? File;
  return (
    <div
      className={`kind-tile${large ? " kind-tile-large" : ""}`}
      data-kind={kind}
      title={KIND_LABELS[kind] ?? kind}
    >
      <Icon size={large ? 25 : 20} strokeWidth={1.9} aria-hidden="true" />
      <span>{KIND_LABELS[kind] ?? kind}</span>
    </div>
  );
}
