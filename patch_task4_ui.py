from pathlib import Path

# ========== Patch 1: ui/types/nsg.ts ==========
p1 = Path("ui/types/nsg.ts")
s1 = p1.read_text(encoding="utf-8")
nl = "\r\n" if "\r\n" in s1[:2000] else "\n"

if "export interface MetricHealth" in s1:
    print("SKIP P1: MetricHealth zaten var")
else:
    # P1a: interface before SimFrame
    old1 = "export interface SimFrame {"
    new1 = '''/** Per-metric KPM sample health for one window. A `null` metric or a `null`
 *  `metric_health` object means "checked and clean"; a value means wrapped or
 *  underflowed samples were dropped before the min/max/mean in `measurements`
 *  were computed. The numbers shown are already cleaned, but the metric as a
 *  whole is suspect - `clean_samples` in nsg_ai/kpm_health.py did the drop. */
export interface MetricHealth {
  dropped: number;
  all_dropped?: boolean;
  caveats?: Record<string, string>;
  [key: string]: unknown;
}

export interface SimFrame {'''
    old1_n = old1.replace("\n", nl); new1_n = new1.replace("\n", nl)
    if s1.count(old1_n) != 1:
        print(f"FAIL P1a: SimFrame anchor {s1.count(old1_n)}")
    else:
        s1 = s1.replace(old1_n, new1_n, 1); print("OK P1a: MetricHealth interface")

    # P1b: add to SimFrame
    old2 = '''  measurements: Record<string, { count: number; min: number; max: number; mean: number }>;
  ues: SimFrameUe[];'''
    new2 = '''  measurements: Record<string, { count: number; min: number; max: number; mean: number }>;
  /** Per-metric sample health: `null`/absent = clean or not checked. */
  metric_health?: Record<string, MetricHealth> | null;
  ues: SimFrameUe[];'''
    old2_n = old2.replace("\n", nl); new2_n = new2.replace("\n", nl)
    if s1.count(old2_n) != 1:
        print(f"FAIL P1b: measurements anchor {s1.count(old2_n)}")
    else:
        s1 = s1.replace(old2_n, new2_n, 1); print("OK P1b: SimFrame.metric_health")

    # P1c: add to SimRunDataset.summary
    old3 = '''        anomalies_fired?: number;
      } & Record<string, unknown>)'''
    new3 = '''        anomalies_fired?: number;
        metric_health?: Record<string, MetricHealth> | null;
      } & Record<string, unknown>)'''
    old3_n = old3.replace("\n", nl); new3_n = new3.replace("\n", nl)
    if s1.count(old3_n) != 1:
        print(f"FAIL P1c: summary anchor {s1.count(old3_n)}")
    else:
        s1 = s1.replace(old3_n, new3_n, 1); print("OK P1c: SimRunDataset.summary.metric_health")

    p1.write_text(s1, encoding="utf-8")


# ========== Patch 2: ui/components/RunTimeline.tsx ==========
p2 = Path("ui/components/RunTimeline.tsx")
s2 = p2.read_text(encoding="utf-8")
nl = "\r\n" if "\r\n" in s2[:2000] else "\n"

# P2a: per-frame badge
old_name = '                  <span className="truncate font-mono text-[9px] text-zinc-500">{name}</span>'
new_name = '''                  <span className="truncate font-mono text-[9px] text-zinc-500">
                    {(() => {
                      const h = frame?.metric_health?.[name];
                      if (!h) return null;
                      const tip =
                        h.caveats?.[name] ??
                        `${h.dropped ?? 0} wrapped sample(s) dropped` +
                        (h.all_dropped ? ' - every sample was bad' : '');
                      return (
                        <span className="mr-1 text-amber-400 cursor-help" title={tip}>
                          \u26a0\ufe0f
                        </span>
                      );
                    })()}
                    {name}
                  </span>'''
old_name_n = old_name.replace("\n", nl); new_name_n = new_name.replace("\n", nl)

if s2.count(old_name_n) == 1:
    s2 = s2.replace(old_name_n, new_name_n, 1); print("OK P2a: per-frame badge")
elif 'className="mr-1 text-amber-400 cursor-help"' in s2:
    print("SKIP P2a: badge zaten var")
else:
    print(f"FAIL P2a: name span anchor {s2.count(old_name_n)}")

# P2b: run-level banner (before freshCount block)
old_banner = '              {freshCount > 0 && ('
new_banner = '''              {Object.keys(data?.summary?.metric_health ?? {}).length > 0 && (
                <div
                  className="flex items-center gap-1.5 text-[10px] text-amber-400"
                  title={Object.entries(data?.summary?.metric_health ?? {})
                    .map(([k, v]) => {
                      const mh = v as { dropped?: number; caveats?: Record<string, string>; all_dropped?: boolean };
                      return `${k}: ${mh.dropped ?? 0} dropped` + (mh.caveats?.[k] ? ` (${mh.caveats[k]})` : '');
                    })
                    .join(' / ')}
                >
                  <AlertTriangle className="h-3 w-3" />
                  <span className="text-amber-400/90">
                    {Object.keys(data?.summary?.metric_health ?? {}).length}
                  </span>
                  <span>metric(s) had wrapped samples dropped</span>
                </div>
              )}
              {freshCount > 0 && ('''
old_banner_n = old_banner.replace("\n", nl); new_banner_n = new_banner.replace("\n", nl)

if s2.count(old_banner_n) == 1:
    s2 = s2.replace(old_banner_n, new_banner_n, 1); print("OK P2b: run-level banner")
elif 'had wrapped samples dropped' in s2:
    print("SKIP P2b: banner zaten var")
else:
    print(f"FAIL P2b: freshCount anchor {s2.count(old_banner_n)}")

p2.write_text(s2, encoding="utf-8")
print("BITTI")
