import { CircleHelp } from "lucide-react";
import {
  type SyntheticEvent,
  useEffect,
  useId,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import { createPortal } from "react-dom";

interface InfoTipProps {
  text: string;
  label?: string;
}

interface Anchor {
  centerX: number;
  top: number;
  bottom: number;
}

export function InfoTip({ text, label = "查看说明" }: InfoTipProps) {
  const [open, setOpen] = useState(false);
  const [anchor, setAnchor] = useState<Anchor | null>(null);
  const [position, setPosition] = useState({ left: 0, top: 0, ready: false });
  const triggerRef = useRef<HTMLButtonElement>(null);
  const tipRef = useRef<HTMLDivElement>(null);
  const tooltipId = useId();

  function show() {
    const rect = triggerRef.current?.getBoundingClientRect();
    if (!rect) return;
    setAnchor({ centerX: rect.left + rect.width / 2, top: rect.top, bottom: rect.bottom });
    setOpen(true);
  }

  useLayoutEffect(() => {
    if (!open || !anchor || !tipRef.current) return;
    const tip = tipRef.current.getBoundingClientRect();
    const margin = 10;
    const left = Math.max(margin, Math.min(anchor.centerX - tip.width / 2, window.innerWidth - tip.width - margin));
    let top = anchor.top - tip.height - 8;
    if (top < margin) top = anchor.bottom + 8;
    setPosition({ left, top, ready: true });
  }, [open, anchor, text]);

  useEffect(() => {
    if (!open) return;
    const close = (event: Event) => {
      const target = event.target;
      if (target instanceof Node && (triggerRef.current?.contains(target) || tipRef.current?.contains(target))) {
        return;
      }
      setOpen(false);
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") setOpen(false);
    };
    const closeOnViewportChange = () => setOpen(false);
    document.addEventListener("pointerdown", close);
    document.addEventListener("keydown", onKeyDown);
    window.addEventListener("scroll", closeOnViewportChange, true);
    window.addEventListener("resize", closeOnViewportChange);
    return () => {
      document.removeEventListener("pointerdown", close);
      document.removeEventListener("keydown", onKeyDown);
      window.removeEventListener("scroll", closeOnViewportChange, true);
      window.removeEventListener("resize", closeOnViewportChange);
    };
  }, [open]);

  function stopActivation(event: SyntheticEvent) {
    event.preventDefault();
    event.stopPropagation();
  }

  return (
    <>
      <button
        ref={triggerRef}
        type="button"
        className="info-tip"
        aria-label={label}
        aria-describedby={open ? tooltipId : undefined}
        aria-expanded={open}
        onMouseEnter={show}
        onMouseLeave={() => setOpen(false)}
        onFocus={show}
        onBlur={() => setOpen(false)}
        onClick={(event) => {
          event.preventDefault();
          event.stopPropagation();
          show();
        }}
        onPointerDown={stopActivation}
      >
        <CircleHelp size={14} strokeWidth={2} aria-hidden="true" />
      </button>
      {open
        ? createPortal(
            <div
              id={tooltipId}
              ref={tipRef}
              role="tooltip"
              className="tooltip-bubble"
              style={{ left: position.left, top: position.top, visibility: position.ready ? "visible" : "hidden" }}
            >
              {text}
            </div>,
            document.body,
          )
        : null}
    </>
  );
}
