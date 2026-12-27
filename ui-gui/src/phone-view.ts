/** What a paired phone reads of Lyra's tasks and results: the same words, without the folders of this computer. Everything
 * of that kind passes here on its way out, so a list, a live update and an opened report cannot differ. The page of them
 * applies it once more, to what it takes from a conversation: those reach the phone whole. */

// A place on this computer: it starts at a known root, at the start of a word. Relative paths, fractions, branch names
// and web addresses are what a report is read for, and stay.
const root = String.raw`(?:~\/|[A-Za-z]:[\\/]|\\\\(?=\w)|\/(?:Users|home|root|private|var|tmp|opt|usr|etc|mnt|media|srv|Library|Applications|Volumes)(?=\/))`;
// Up to a space, quote, bracket or full-width mark. A bracket pair or an escaped space inside a name belongs to it.
const name = String.raw`(?:\\ |\([^\s()]*\)|[^\s'"<>\x60|()\[\]{},;，。；：、！？（）「」『』【】《》“”])*`;
// Folders such as "Application Support" and "Program Files (x86)": capitalised words with a separator after them. Other
// words after a space are taken for the sentence going on, since nothing in the text tells them apart.
const spaced = String.raw`(?:(?<!\.\w{1,5})(?: (?:[A-Z][a-z]\w*|-|\(x86\)))+(?=[\\/])${name})*`;
const place = new RegExp(String.raw`https?:\/\/[^\s'"<>]+|(["'])((?:file:\/\/)?${root}[^"'\n]*)\1|(?<![\w.~\/\\-])(?:file:\/\/)?${root}${name}${spaced}`, "g");
const home = /^(?:file:\/\/)?(?:~|\/(?:Users|home)\/[^\\/]*|[A-Za-z]:[\\/]Users[\\/][^\\/]*|\\\\[^\\/]+|[A-Za-z]:)?/;

/** Its last name, with neither the folders nor the account they are in. */
function shortened(path: string): string {
  const last = path.replace(home, "").split(/(?:\\(?! )|\/)+/).filter(Boolean).at(-1);
  return last ? "…/" + last : "…";
}

export function withoutLocalPaths(text: string): string {
  return text.replace(place, (found: string, quote?: string, quoted?: string) =>
    /^https?:/.test(found) ? found : quoted ? quote + shortened(quoted) + quote : shortened(found));
}

/** A copy with every text shortened so and without the `workspace` fields, which name nothing but such a folder. */
export function phoneView<T>(value: T): T {
  if (typeof value === "string") return withoutLocalPaths(value) as T;
  if (Array.isArray(value)) return value.map(phoneView) as T;
  if (!value || typeof value !== "object") return value;
  return Object.fromEntries(Object.entries(value).filter(([key]) => key !== "workspace").map(([key, item]) => [
    key, key === "denials" && Array.isArray(item) ? item.map(() => "这次请求未获允许") : phoneView(item),
  ])) as T;
}
