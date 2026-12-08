/* vcatcher page probe.
 *
 * Injected before any page script runs (Playwright add_init_script). It observes
 * what CDP cannot see: MediaSource/SourceBuffer activity and blob: URLs, which
 * never produce a network request of their own.
 *
 * Nothing here changes playback behaviour: every hook delegates to the original
 * implementation, and the whole installer is wrapped in a try/catch so a broken
 * probe can never break the page.
 *
 * Exposes: window.__vcatcherProbe.snapshot()
 */
(() => {
  "use strict";
  try {
    if (window.__vcatcherProbe) return;

    const MAX_EVENTS = 200;
    const MAX_SIZE = 2000;

    const state = {
      version: 1,
      sources: {}, // msId -> { mimeTypes: string[], sourceBuffers: number }
      blobs: {}, // blobUrl -> { type, size, mseId, revoked }
      append: { total: 0, count: 0, byMime: {} },
      elements: [],
      drm: { keySystems: [], supported: [], encrypted: [], mediaKeys: 0 },
    };

    let msSeq = 0;
    const msIds = new WeakMap();
    const sbMime = new WeakMap();

    const clamp = (value, max) => Math.max(-max, Math.min(max, value));

    function trim(map) {
      const keys = Object.keys(map);
      if (keys.length > MAX_SIZE) {
        for (const key of keys.slice(0, keys.length - MAX_SIZE)) delete map[key];
      }
    }

    function push(list, item) {
      list.push(item);
      if (list.length > MAX_EVENTS) list.splice(0, list.length - MAX_EVENTS);
    }

    function msId(ms) {
      let id = msIds.get(ms);
      if (!id) {
        msSeq += 1;
        id = "ms" + msSeq;
        msIds.set(ms, id);
        state.sources[id] = { mimeTypes: [], sourceBuffers: 0 };
        trim(state.sources);
      }
      return id;
    }

    // ---- MediaSource / SourceBuffer ------------------------------------
    const MS = window.MediaSource;
    if (MS && MS.prototype && typeof MS.prototype.addSourceBuffer === "function") {
      const origAdd = MS.prototype.addSourceBuffer;
      MS.prototype.addSourceBuffer = function (mime) {
        const sb = origAdd.apply(this, arguments);
        try {
          const info = state.sources[msId(this)];
          info.mimeTypes.push(String(mime));
          info.sourceBuffers += 1;
          if (sb) {
            sbMime.set(sb, String(mime));
            if (typeof sb.appendBuffer === "function") {
              const origAppend = sb.appendBuffer;
              sb.appendBuffer = function (buf) {
                try {
                  const len = buf && typeof buf.byteLength === "number" ? buf.byteLength : 0;
                  state.append.total += len;
                  state.append.count += 1;
                  const key = sbMime.get(sb) || "unknown";
                  state.append.byMime[key] = (state.append.byMime[key] || 0) + len;
                } catch (err) {
                  /* observation only */
                }
                return origAppend.apply(this, arguments);
              };
            }
          }
        } catch (err) {
          /* observation only */
        }
        return sb;
      };
    }

    // ---- blob: URL -> object mapping -----------------------------------
    const urlApi = window.URL;
    if (urlApi && typeof urlApi.createObjectURL === "function") {
      const origCreate = urlApi.createObjectURL.bind(urlApi);
      const origRevoke = urlApi.revokeObjectURL.bind(urlApi);
      urlApi.createObjectURL = function (obj) {
        const url = origCreate(obj);
        try {
          state.blobs[url] = {
            type: obj && obj.type ? String(obj.type) : "",
            size: obj && typeof obj.size === "number" ? obj.size : null,
            mseId: MS && obj instanceof MS ? msId(obj) : null,
            revoked: false,
          };
          trim(state.blobs);
        } catch (err) {
          /* observation only */
        }
        return url;
      };
      if (typeof origRevoke === "function") {
        urlApi.revokeObjectURL = function (url) {
          try {
            if (state.blobs[url]) state.blobs[url].revoked = true;
          } catch (err) {
            /* observation only */
          }
          return origRevoke(url);
        };
      }
    }

    // ---- DRM -----------------------------------------------------------
    const nav = window.navigator;
    if (nav && typeof nav.requestMediaKeySystemAccess === "function") {
      const origAccess = nav.requestMediaKeySystemAccess.bind(nav);
      nav.requestMediaKeySystemAccess = function (keySystem, configs) {
        try {
          const key = String(keySystem);
          if (state.drm.keySystems.indexOf(key) === -1) push(state.drm.keySystems, key);
        } catch (err) {
          /* observation only */
        }
        const promise = origAccess(keySystem, configs);
        try {
          const key = String(keySystem);
          promise.then(
            () => {
              if (state.drm.supported.indexOf(key) === -1) push(state.drm.supported, key);
            },
            () => {}
          );
        } catch (err) {
          /* observation only */
        }
        return promise;
      };
    }

    const HME = window.HTMLMediaElement;
    if (HME && HME.prototype && typeof HME.prototype.setMediaKeys === "function") {
      const origSetKeys = HME.prototype.setMediaKeys;
      HME.prototype.setMediaKeys = function (keys) {
        try {
          if (keys) state.drm.mediaKeys += 1;
        } catch (err) {
          /* observation only */
        }
        return origSetKeys.apply(this, arguments);
      };
    }

    // 'encrypted' fires on the media element; capture phase works either way.
    document.addEventListener(
      "encrypted",
      (ev) => {
        try {
          const target = ev.target || {};
          push(state.drm.encrypted, {
            initDataType: String(ev.initDataType || ""),
            tag: String(target.tagName || ""),
            src: String(target.currentSrc || target.src || ""),
          });
        } catch (err) {
          /* observation only */
        }
      },
      true
    );

    // ---- element state --------------------------------------------------
    function collectElements() {
      const out = [];
      const nodes = document.querySelectorAll("video, audio");
      for (let i = 0; i < nodes.length && out.length < MAX_EVENTS; i += 1) {
        const el = nodes[i];
        const ranges = [];
        try {
          const buffered = el.buffered;
          for (let r = 0; r < buffered.length && r < 8; r += 1) {
            ranges.push([
              clamp(buffered.start(r), 1e9),
              clamp(buffered.end(r), 1e9),
            ]);
          }
        } catch (err) {
          /* ignore */
        }
        out.push({
          tag: String(el.tagName || "").toLowerCase(),
          src: String(el.src || ""),
          currentSrc: String(el.currentSrc || ""),
          readyState: typeof el.readyState === "number" ? el.readyState : 0,
          paused: !!el.paused,
          duration: typeof el.duration === "number" && isFinite(el.duration) ? el.duration : null,
          width: el.videoWidth || 0,
          height: el.videoHeight || 0,
          hasMediaKeys: !!el.mediaKeys,
          buffered: ranges,
        });
      }
      return out;
    }

    function snapshot() {
      state.elements = collectElements();
      return JSON.parse(JSON.stringify(state));
    }

    window.__vcatcherProbe = { snapshot, version: 1 };
  } catch (err) {
    /* a failing probe must never break the page */
  }
})();
