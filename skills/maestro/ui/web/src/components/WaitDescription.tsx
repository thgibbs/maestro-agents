import { LinkedText } from "./RichText.tsx";

const INLINE_CHARS = 220;
const INLINE_LINES = 3;
const PREVIEW_CHARS = 180;

function makePreview(text: string): string {
  const firstTwo = text.split("\n").slice(0, 2).join(" ").replace(/\s+/g, " ").trim();
  if (firstTwo.length <= PREVIEW_CHARS) {
    return firstTwo + "…";
  }
  return firstTwo.slice(0, PREVIEW_CHARS - 1).trimEnd() + "…";
}

export function WaitDescription({
  text,
  className,
}: {
  readonly text: string | null | undefined;
  readonly className?: string;
}) {
  if (!text || !text.trim()) {
    return null;
  }
  const lines = text.split("\n");
  const isLong = text.length > INLINE_CHARS || lines.length > INLINE_LINES;
  const extra = className ? " " + className : "";

  if (!isLong) {
    return (
      <div className={"wdesc" + extra}>
        <LinkedText text={text} />
      </div>
    );
  }

  return (
    <details className={"wdesc-fold" + extra}>
      <summary className="wdesc-sum">
        <span className="wdesc-prev">{makePreview(text)}</span>
        <span className="wdesc-tog" />
      </summary>
      <div className="wdesc-body">
        <LinkedText text={text} />
      </div>
    </details>
  );
}
