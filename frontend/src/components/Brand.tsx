export function BrandMark({ size = 38 }: { size?: number }) {
  return (
    <span className="brand-mark" style={{ width: size, height: size }} aria-hidden="true">
      <svg viewBox="0 0 32 32" fill="none">
        <circle
          cx="16"
          cy="16"
          r="11.2"
          stroke="currentColor"
          strokeWidth="1.4"
          strokeDasharray="2.2 3.2"
          opacity="0.5"
        />
        <rect x="6.2" y="8.4" width="17.2" height="15.2" rx="4.5" stroke="currentColor" strokeWidth="2.1" />
        <path d="M13.2 12.2 19.4 16l-6.2 3.8z" fill="currentColor" />
        <circle cx="25.2" cy="7.4" r="2.5" fill="#8df5dc" />
      </svg>
    </span>
  );
}

export function Brand() {
  return (
    <a className="brand" href="#/workbench" aria-label="视频捕手 · 工作台">
      <BrandMark />
      <span className="brand-copy">
        <strong>视频捕手</strong>
        <small>vcatcher</small>
      </span>
    </a>
  );
}
