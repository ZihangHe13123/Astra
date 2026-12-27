/** Conservative ambiguity rule: bare amounts remain text, explicitly paired
 * numeric formulas such as $100$ or $2+3$ remain math. This is not TeX parsing. */
export function looksLikeAmount(body: string, following: string): boolean {
  const nextOpener = /\s$/u.test(body) && /\S/u.test(following);
  body = body.trim();
  if (!body) return true;
  if (!/^\d/.test(body)) return false;
  const explicitMath = /[\\^_{}=+*/<>]/.test(body);
  const currencyWords = /^\d[\d,.]*\s*(?:(?:USD|EUR|GBP|JPY|CNY|RMB|AUD|CAD|HKD|dollars?|euros?|pounds?|per|and|or|to)\b|a\s+(?:month|year|week|day)\b|美元|欧元|英镑|元|块|涨到|降到|至|到)/i.test(body);
  // Two dollar-prefixed numbers separated by punctuation, a unit or
  // an operator are prices. A complete formula such as $2/3$4 still wins.
  const amountRange = /\d/.test(following)
    && (/^\d[\d,.\s-]*$/u.test(body)
      || /^\d[\d,.]*(?:\/(?:天|月|年|次|day|month|year|[mk]?tok))?\s*[-+*/~,，、;；～–—→]?$/iu.test(body));
  return amountRange || !explicitMath && (currencyWords || nextOpener);
}
