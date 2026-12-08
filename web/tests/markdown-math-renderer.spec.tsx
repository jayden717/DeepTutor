import { render, waitFor } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import QuizBlock from "@/app/(workspace)/learning/books/components/blocks/QuizBlock";
import MarkdownRenderer from "@/components/common/MarkdownRenderer";
import { initI18n } from "@/i18n/init";
import type { Block } from "@/lib/book-types";

initI18n("zh");

describe("math Markdown rendering", () => {
  it("renders the plain inline formulas from the reported chat response with KaTeX", async () => {
    const { container } = render(
      <MarkdownRenderer
        content="假设有一个函数 $f(x)$，在 $x=2$ 这个点上，函数值趋近 $5$。"
        variant="prose"
      />,
    );

    await waitFor(
      () => {
        expect(container.querySelectorAll(".katex")).toHaveLength(3);
      },
      { timeout: 5000 },
    );
    expect(container).not.toHaveTextContent("$f(x)$");
    expect(container).not.toHaveTextContent("$x=2$");
  });

  it("renders both lists in the original coordinate sentence", async () => {
    const { container } = render(
      <MarkdownRenderer content="因此 $A、B、C$ 的坐标分别是 $-3、1、6$。" />,
    );

    await waitFor(() => {
      const formulas = Array.from(
        container.querySelectorAll(".katex-html"),
        (formula) => formula.textContent,
      );
      expect(formulas).toEqual(["A、B、C", "−3、1、6"]);
    });
    expect(container).not.toHaveTextContent("$A、B、C$");
  });

  it("keeps absolute values and the following text in their table cells", async () => {
    const content = [
      "| 时间范围 | P 的坐标 | Q 的坐标 | 距离 |",
      "| --- | --- | --- | --- |",
      "| $1\\le t<4$ | $-3+t$ | $8-2t$ | $|11-3t|$ |",
      "| $t\\ge 4$ | $5-t$ | $8-2t$ | $|3-t|$ |",
      "",
      "看到的条件 | 对应的做法",
      "--- | ---",
      "两点距离等于某个数 | 用 $|x_P-x_Q|$ 列方程；解完逐个检查是否在对应的时间段内。",
    ].join("\n");
    const { container } = render(<MarkdownRenderer content={content} />);

    await waitFor(() => {
      const rows = Array.from(container.querySelectorAll("tbody tr"));
      expect(rows.map((row) => row.children.length)).toEqual([4, 4, 2]);
      const distances = rows.map((row) => row.lastElementChild!);
      const formulas = distances.map((cell) =>
        cell.querySelector(".katex-html")?.textContent?.replace(/\u200b/g, ""),
      );
      expect(formulas).toEqual(["∣11−3t∣", "∣3−t∣", "∣xP−xQ∣"]);
      expect(distances[2]).toHaveTextContent(
        "列方程；解完逐个检查是否在对应的时间段内。",
      );
    });
  });

  it("preserves cell separators in price rows alongside table math", async () => {
    const content = [
      "| 左列 | 右列 |",
      "| :--- | ---: |",
      "| $5 | $10 |",
      "| 函数值 | $\\left|x\\right|$ |",
      "| 文字 | $\\text{a|b}$ |",
      "| 双竖线 | $\\|x\\|$ |",
    ].join("\n");
    const { container } = render(<MarkdownRenderer content={content} />);

    await waitFor(() => {
      const rows = container.querySelectorAll("tbody tr");
      expect(rows[0]?.children[0]).toHaveTextContent("$5");
      expect(rows[0]?.children[1]).toHaveTextContent("$10");
      expect(container.querySelectorAll(".katex")).toHaveLength(3);
      expect(rows[1]?.querySelector(".katex-html")).toHaveTextContent("∣x∣");
      expect(rows[2]?.querySelector(".katex-mathml mtext")).toHaveTextContent("a|b");
      expect(rows[3]?.querySelector(".katex-mathml mrow")).toHaveTextContent("∥x∥");
    });
  });

  it("renders the formulas a model wrote without $ delimiters", async () => {
    const { container } = render(
      <MarkdownRenderer
        content={"反演律 \\overline{A+B}=\\bar{A}\\bar{B} 必须熟练。"}
        variant="prose"
      />,
    );

    await waitFor(() => {
      expect(container.querySelectorAll(".katex")).toHaveLength(1);
    });
    // KaTeX keeps the source in a MathML <annotation>, so assert on what the
    // reader actually sees rather than on the element's text content.
    expect(container.querySelector(".katex-html")?.textContent).not.toContain(
      "\\overline",
    );
  });

  it("renders a formula the model put in a code span", async () => {
    const { container } = render(
      <MarkdownRenderer
        content={"反演律 `\\overline{A+B}=\\bar{A}\\bar{B}` 必须熟练。"}
        variant="prose"
      />,
    );

    await waitFor(() => {
      expect(container.querySelectorAll(".katex")).toHaveLength(1);
    });
    expect(container.querySelector("code")).toBeNull();
  });

  it("keeps prices as prices in a message that also renders maths", async () => {
    const { container } = render(
      <MarkdownRenderer
        content={"设 $x=1$。门票 $5 和 $10，共 $15。"}
        variant="prose"
      />,
    );

    await waitFor(() => {
      expect(container.querySelectorAll(".katex").length).toBeGreaterThanOrEqual(
        1,
      );
    });
    expect(container).toHaveTextContent("门票 $5 和 $10，共 $15。");
  });

  it("renders generated quiz stems and option formulas with KaTeX", async () => {
    const block: Block = {
      id: "math-quiz",
      type: "quiz",
      status: "ready",
      title: "",
      params: {},
      payload: {
        questions: [
          {
            question_id: "q1",
            question: "若 $f(x)=x^2$，则 $f(2)$ 等于多少？",
            question_type: "multiple_choice",
            options: { A: "$2$", B: "$4$" },
            correct_answer: "B",
            explanation: "代入可得 $f(2)=2^2=4$。",
          },
        ],
      },
      source_anchors: [],
      metadata: {},
      error: "",
      created_at: 0,
      updated_at: 0,
    };

    const { container } = render(<QuizBlock block={block} />);

    await waitFor(() => {
      expect(container.querySelectorAll(".katex").length).toBeGreaterThanOrEqual(
        4,
      );
    });
    expect(container).not.toHaveTextContent("$f(x)=x^2$");
    expect(container).not.toHaveTextContent("$4$");
  });
});
