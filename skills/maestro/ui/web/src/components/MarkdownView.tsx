import { Fragment } from "react";
import { parseMarkdown, type InlineNode, type ListBlock } from "../lib/markdown.ts";

function InlineNodes({ nodes }: { readonly nodes: readonly InlineNode[] }) {
  return (
    <>
      {nodes.map((node, index) => {
        if (node.kind === "code") return <code key={index}>{node.value}</code>;
        if (node.kind === "bold") return <b key={index}>{node.value}</b>;
        if (node.kind === "em") return <i key={index}>{node.value}</i>;
        if (node.kind === "link") {
          return (
            <a key={index} href={node.href} target="_blank" rel="noopener noreferrer">
              {node.label}
            </a>
          );
        }
        if (node.kind === "muted_link") {
          return (
            <span key={index} className="mlink" title={node.rawUrl}>
              {node.label}
            </span>
          );
        }
        return <Fragment key={index}>{node.value}</Fragment>;
      })}
    </>
  );
}

/** A sideways scroller the keyboard can reach: a Tab stop with a name, for a reader with no pointer. */
function scroller(on: boolean, name: string) {
  return on ? { tabIndex: 0, role: "region", "aria-label": name } : {};
}

function ListView({ list, focusable }: { readonly list: ListBlock; readonly focusable: boolean }) {
  const Tag = list.ordered ? "ol" : "ul";
  return (
    <Tag>
      {list.items.map((item, ii) => {
        const checked = list.checked?.[ii];
        return (
          <li key={ii} className={typeof checked === "boolean" ? "tk" : undefined}>
            {typeof checked === "boolean" ? <input type="checkbox" checked={checked} disabled readOnly /> : null}
            <InlineNodes nodes={item} />
            {list.nested?.[ii]?.map((child, ci) =>
              child.kind === "list" ? (
                <ListView key={ci} list={child} focusable={focusable} />
              ) : child.kind === "code" ? (
                <pre key={ci} {...scroller(focusable, "Code")}>
                  <code>{child.code}</code>
                </pre>
              ) : child.kind === "paragraph" ? (
                <p key={ci}>
                  <InlineNodes nodes={child.children} />
                </p>
              ) : null,
            )}
          </li>
        );
      })}
    </Tag>
  );
}

export function MarkdownView({
  text,
  className = "md",
  focusableScrollers = false,
}: {
  readonly text: string;
  readonly className?: string | undefined;
  /** In a dialog's focus trap, a wide code block or table is out of the keyboard's reach without this. */
  readonly focusableScrollers?: boolean | undefined;
}) {
  const blocks = parseMarkdown(text);
  return (
    <div className={className}>
      {blocks.map((block, index) => {
        if (block.kind === "code") {
          return (
            <pre key={index} {...scroller(focusableScrollers, "Code")}>
              <code>{block.code}</code>
            </pre>
          );
        }
        if (block.kind === "heading") {
          return (
            <div key={index} className={`mh mh${block.level}`}>
              <InlineNodes nodes={block.children} />
            </div>
          );
        }
        if (block.kind === "hr") {
          return <hr key={index} />;
        }
        if (block.kind === "table") {
          return (
            <div key={index} className="mt" {...scroller(focusableScrollers, "Table")}>
              <table>
                <tbody>
                  <tr>
                    {block.headers.map((cell, ci) => (
                      <th key={ci}>
                        <InlineNodes nodes={cell} />
                      </th>
                    ))}
                  </tr>
                  {block.rows.map((row, ri) => (
                    <tr key={ri}>
                      {row.map((cell, ci) => (
                        <td key={ci}>
                          <InlineNodes nodes={cell} />
                        </td>
                      ))}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          );
        }
        if (block.kind === "list") {
          return <ListView key={index} list={block} focusable={focusableScrollers} />;
        }
        if (block.kind === "blockquote") {
          return (
            <blockquote key={index}>
              <InlineNodes nodes={block.children} />
            </blockquote>
          );
        }
        return (
          <p key={index}>
            <InlineNodes nodes={block.children} />
          </p>
        );
      })}
    </div>
  );
}
