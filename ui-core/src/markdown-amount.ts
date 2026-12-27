/** Conservative ambiguity rule: bare amounts remain text, explicitly paired
 * numeric formulas such as $100$ or $2+3$ remain math. This is not TeX parsing. */
export function looksLikeAmount(body: string, following: string): boolean {
  const nextOpener = /\s$/u.test(body) && /\S/u.test(following);
  body = body.trim();
  if (!body) return true;
  if (!/^\d/.test(body)) return false;
  const explicitMath = /[\\^_{}=+*/<>]/.test(body);
  // Require a price label or separator after a divisor. A plain "$2/m$4"
  // or "$2/m + 1$" is still a paired expression.
  const unit = /^\d[\d,.]*\s*\/\s*\d*(?:[kmb]|百万|千|万|亿|天|月|年|次|day|week|month|year|tokens?)(?=$|[\s,，、;；:：])/iu.exec(body);
  if (unit && (/tokens?$/iu.test(unit[0])
      || /^\s*(?:(?:tokens?|and|or|to)\b|\p{Script=Han}|[,，、;；:：])/iu.test(body.slice(unit[0].length)))) return true;
  if (!explicitMath && /\p{Script=Han}/u.test(body)) return true;
  if (/^\d[\d,.]*\*\*\s*(?:[\p{Script=Han}，,、；;]+|and|or|to)\s*\*\*$/iu.test(body) && /\d/u.test(following)) return true;
  const currencyWords = /^\d[\d,.]*\s*(?:(?:USD|EUR|GBP|JPY|CNY|RMB|AUD|CAD|HKD|dollars?|euros?|pounds?|per|and|or|to)\b|a\s+(?:month|year|week|day)\b|美元|欧元|英镑|元|块|涨到|降到|至|到)/i.test(body);
  // Two dollar-prefixed numbers separated by punctuation, a unit or
  // an operator are prices. A complete formula such as $2/3$4 still wins.
  const amountRange = /\d/.test(following)
    && (/^\d[\d,.\s-]*$/u.test(body)
      || /^\d[\d,.]*(?:\/(?:天|月|年|次|day|month|year|[mk]?tok))?\s*[-+*/~,，、;；～–—→]?$/iu.test(body));
  return amountRange || !explicitMath && (currencyWords || nextOpener);
}

/** Omit following while awaiting a second dollar. Empty string means it ends the line. */
export function isLiteralDollar(body: string, following?: string): boolean {
  const variable = /^[A-Z_][A-Z0-9_]*(?:[/\\][\w.~/\\-]*)?(?=$|[\s,:;，、：；。])/u.exec(body);
  if (following === undefined) return !body || /^\d/u.test(body) || !!variable;
  if (variable && /[\s,:;，、：；。]$/u.test(body)) {
    // The next dollar can open a price or numeric formula. Look for the
    // separator after the shell reference, not the first letter of its neighbour.
    const tail = body.slice(variable[0].length);
    if (/^[\s,:;，、：；。]+(?:\p{Script=Han}|and\b|or\b|then\b)/iu.test(tail)
      || /^[,:;，、：；。]\s*$/u.test(tail)
      || (/^\s+$/u.test(tail) && /[\w]/u.test(following) && /^[A-Z_]\w/u.test(variable[0]))) return true;
  }
  return looksLikeAmount(body, following);
}
