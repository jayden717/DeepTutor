/**
 * GFM table detection and separation for card-sized Markdown.
 *
 * Card stems are rendered through `InlineMarkdown`, which only switches to the
 * rich renderer for maths, emphasis, code and links. A stem whose only markup
 * is a table therefore used to reach the learner as raw `|` rows, pipes and
 * dashes included. These helpers let that renderer recognise and lay out a
 * table without turning every one-line stem into a block document.
 */

// The row GFM reads as a table header separator: cells of hyphens with
// optional alignment colons, at least one pipe somewhere on the line.
const TABLE_DELIMITER_ROW_REGEX =
  /^\s*\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)*\|?\s*$/;

const PIPE_OR_ESCAPE = /\\.|(\|)/g;
const INLINE_CODE_OR_MATH =
  /\\.|(`+)(?!`)[^\r\n]*?(?<!`)\1(?!`)|(?<!\$)(\${1,2})(?![\s$])((?:\\.|[^\\$\r\n])+?)(?<!\s)\2(?![$\d])/g;
const TABLE_INTERRUPTING_BLOCK =
  /^(?: {4}|\t| {0,3}(?:[>#]|(?:[-+*]|\d{1,9}[.)])[ \t]|<\/?[A-Za-z]))/;

// KaTeX's single bar is \vert in maths and \textbar inside a text group.
// A Markdown-escaped pipe (\|) would reach KaTeX as a double bar.
const TABLE_MATH_PIPE = "\\TextOrMath{\\textbar}{\\vert}";

function isTableDelimiterRow(line: string): boolean {
  return (
    line.includes("|") &&
    line.includes("-") &&
    TABLE_DELIMITER_ROW_REGEX.test(line)
  );
}

function tableColumnCount(line: string): number {
  const row = line.trim().replace(/^\|/, "");
  let columns = 1;
  for (const match of row.matchAll(PIPE_OR_ESCAPE)) {
    if (match[1] && match.index !== row.length - 1) columns++;
  }
  return columns;
}

function repairMathPipesInRow(line: string, columns: number): string {
  if (!line.includes("$") || tableColumnCount(line) <= columns) return line;

  const repaired = line.replace(
    INLINE_CODE_OR_MATH,
    (token, _code: string | undefined, delimiter?: string, math?: string) => {
      if (!delimiter || !math) return token;
      const withSafePipes = math.replace(PIPE_OR_ESCAPE, (part, pipe) =>
        pipe ? TABLE_MATH_PIPE : part,
      );
      return `${delimiter}${withSafePipes}${delimiter}`;
    },
  );

  // A candidate can span cells with stray dollar signs. Only take the rewrite
  // when it restores the width declared by the separator row.
  return tableColumnCount(repaired) === columns ? repaired : line;
}

/** Keep single-line TeX pipes out of GFM's column splitting. Expects prose. */
export function repairMarkdownTableMath(content: string): string {
  if (!content.includes("|") || !content.includes("$")) return content;

  const lines = content.split("\n");
  for (let index = 1; index < lines.length; index++) {
    const divider = lines[index];
    const header = lines[index - 1];
    if (
      !isTableDelimiterRow(divider) ||
      TABLE_INTERRUPTING_BLOCK.test(divider) ||
      !header.includes("|") ||
      TABLE_INTERRUPTING_BLOCK.test(header)
    ) {
      continue;
    }

    const columns = tableColumnCount(divider);
    const repairedHeader = repairMathPipesInRow(header, columns);
    if (tableColumnCount(repairedHeader) !== columns) continue;
    lines[index - 1] = repairedHeader;

    let row = index + 1;
    while (
      row < lines.length &&
      lines[row].includes("|") &&
      !TABLE_INTERRUPTING_BLOCK.test(lines[row])
    ) {
      lines[row] = repairMathPipesInRow(lines[row], columns);
      row++;
    }
    index = row - 1;
  }
  return lines.join("\n");
}

/** Does this string contain a GFM table? */
export function hasMarkdownTable(content: string): boolean {
  if (!content || !content.includes("|")) return false;
  return String(content).split("\n").some(isTableDelimiterRow);
}

/**
 * Put a blank line after every table.
 *
 * GFM has no end marker for a table: it keeps consuming lines as rows until a
 * blank line or a new block starts. A tutor often writes the question right
 * under the table ("…如下：\n| a | b |\n|---|---|\n| 1 | 2 |\n下列说法…"), so that
 * closing sentence was parsed as one more single-cell row. Separating the
 * table restores it as the paragraph it was written as.
 */
export function separateMarkdownTables(content: string): string {
  if (!content || !content.includes("|")) return content;
  const lines = String(content).split("\n");
  const out: string[] = [];

  for (let i = 0; i < lines.length; i++) {
    out.push(lines[i]);
    if (!isTableDelimiterRow(lines[i]) || i === 0 || !lines[i - 1].includes("|"))
      continue;

    // Consume the body rows that visibly belong to this table.
    let row = i + 1;
    while (row < lines.length && lines[row].includes("|")) {
      out.push(lines[row]);
      row++;
    }
    if (row < lines.length && lines[row].trim() !== "") out.push("");
    i = row - 1;
  }

  return out.join("\n");
}
