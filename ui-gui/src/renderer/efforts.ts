/** The reasoning efforts the desktop offers, with the names it shows: the composer's picker and WeChat's setting. */
export const EFFORTS = [["low", "低"], ["high", "高"], ["xhigh", "超高"], ["max", "最高"]] as const;

export function ptcLabel(mode?: "native" | "code" | "both"): string {
  if (mode === "code") return "PTC";
  if (mode === "both") return "PTC+原生";
  return "";
}
