import { describe, expect, it } from "vitest";

import {
  extractPatternTerms,
  prepareFtsMatch,
  reciprocalRankScore,
} from "../../../core/storage/keyword.js";

describe("storage/keyword.prepareFtsMatch", () => {
  it("returns null for empty input", () => {
    expect(prepareFtsMatch("")).toBeNull();
    expect(prepareFtsMatch("    ")).toBeNull();
  });

  it("AND-joins ASCII tokens, dropping ones below the trigram window", () => {
    const out = prepareFtsMatch("docker compose up");
    expect(out).toBe('"docker" "compose"');
    // "up" (length 2) is below trigram width → dropped from FTS
    // (caller should also build patternTerms for it).
  });

  it("emits CJK runs as standalone tokens when ≥3 chars", () => {
    const out = prepareFtsMatch("帮我部署 docker 容器服务");
    // "帮我部署" (4 chars) and "容器服务" (4 chars) are both ≥3.
    // "docker" (6) survives. Order is set-stable.
    expect(out).toContain('"帮我部署"');
    expect(out).toContain('"容器服务"');
    expect(out).toContain('"docker"');
  });

  it("returns null when only short CJK remains (caller falls back to pattern)", () => {
    expect(prepareFtsMatch("唐波")).toBeNull(); // 2-char CJK only
  });

  it("keeps short CJK and mixed ASCII+CJK terms in cjk mode", () => {
    const out = prepareFtsMatch("早报 API配置 C盘", { tokenizer: "cjk" });
    expect(out).toContain('"早报"');
    expect(out).toContain('"API"');
    expect(out).toContain('"配置"');
    expect(out).toContain('"C盘"');
  });

  it("escapes quotes inside tokens for FTS5 phrase syntax", () => {
    const out = prepareFtsMatch('check "quoted" word');
    // FTS5 phrase syntax doubles the inner quote.
    expect(out).toBe('"check" "quoted" "word"');
  });

  it("strips punctuation that would otherwise become part of a phrase", () => {
    const out = prepareFtsMatch("React, Vue (Vite) — modern build tools");
    // Each ≥3-char token survives; commas / parens / em-dash dropped.
    // FTS5 trigram tokenizer is case-insensitive at MATCH time, so we
    // preserve original case in the phrase tokens.
    expect(out).toContain('"React"');
    expect(out).toContain('"Vue"');
    expect(out).toContain('"Vite"');
    expect(out).toContain('"modern"');
    expect(out).toContain('"tools"');
  });
});

describe("storage/keyword.extractPatternTerms", () => {
  it("returns 2-char content/tech ASCII tokens while filtering English function words", () => {
    const out = extractPatternTerms("go docker py ts db v2 we do us is or to of in on at it be up");
    expect(out).toEqual(expect.arrayContaining(["go", "py", "ts", "db", "v2"]));
    expect(out).not.toContain("docker");
    for (const stop of ["we", "do", "us", "is", "or", "to", "of", "in", "on", "at", "it", "be", "up"]) {
      expect(out).not.toContain(stop);
    }
  });

  it("drops 2-letter English stopwords from natural-language questions", () => {
    expect(extractPatternTerms("what do we usually talk about")).toEqual([]);
    expect(extractPatternTerms("how is our ci setup on go")).toEqual(
      expect.arrayContaining(["ci", "go"]),
    );
  });

  it("emits CJK bigrams over each CJK run", () => {
    const out = extractPatternTerms("帮我部署");
    expect(out).toContain("部署");
    expect(out).not.toContain("帮我");
    expect(out).not.toContain("我部");
  });

  it("removes conversational CJK bigrams from long personal-fact queries", () => {
    const out = extractPatternTerms("你还记得我喜欢什么吗");

    expect(out).toContain("喜欢");
    expect(out).not.toContain("你还");
    expect(out).not.toContain("还记");
    expect(out).not.toContain("得我");
    expect(out).not.toContain("什么");
    expect(out).not.toContain("么吗");
  });

  it("keeps content bigrams while removing grammatical bridges", () => {
    const out = extractPatternTerms("我爱吃的水果呢");

    expect(out).toEqual(expect.arrayContaining(["爱吃", "水果"]));
    expect(out).not.toEqual(expect.arrayContaining(["我爱", "吃的", "的水", "果呢"]));
  });

  it("keeps 2-char CJK runs as a single bigram", () => {
    const out = extractPatternTerms("唐波 是 产品经理");
    expect(out).toContain("唐波");
    expect(out).toContain("产品");
    expect(out).toContain("品经");
    expect(out).toContain("经理");
  });

  it("dedupes overlapping bigrams across runs", () => {
    const out = extractPatternTerms("唐波 唐波");
    expect(out.filter((t) => t === "唐波")).toEqual(["唐波"]);
  });

  it("ignores punctuation between CJK chars (treats as separator)", () => {
    const out = extractPatternTerms("唐波，李雷");
    expect(out).toContain("唐波");
    expect(out).toContain("李雷");
    expect(out).not.toContain("波，");
  });
});

describe("storage/keyword.reciprocalRankScore", () => {
  it("monotone-decreasing in rank, with default k=60", () => {
    const a = reciprocalRankScore(0);
    const b = reciprocalRankScore(1);
    const c = reciprocalRankScore(10);
    expect(a).toBeGreaterThan(b);
    expect(b).toBeGreaterThan(c);
    expect(a).toBeCloseTo(1 / 61);
  });
});
