import { Fragment, useSyncExternalStore } from "react";
import { splitIdRefs } from "../lib/idRefs.ts";
import { parseRich, type RichNode } from "../lib/markdown.ts";
import { useAppStores } from "./AppContext.tsx";

export function LinkedText({ text }: { readonly text: string }) {
  const { streamStore, overlayStore, overlayBridge } = useAppStores();
  const pattern = useSyncExternalStore(streamStore.subscribe, () => streamStore.getSnapshot().idPattern);
  const parts = splitIdRefs(text, pattern);

  return (
    <>
      {parts.map((part, index) => {
        if (part.ref === undefined) {
          return <Fragment key={index}>{part.text}</Fragment>;
        }
        const ref = part.ref;
        // A PR or issue has no view of its own here: its GitHub preview pops up.
        const preview = ref.includes("#");
        const open = (ev: { stopPropagation: () => void }) => {
          ev.stopPropagation();
          if (preview) overlayStore.openIdCard(ref);
          else overlayBridge?.openLinked(ref);
        };
        return (
          <button
            key={index}
            type="button"
            className="idref"
            title={preview ? "What is " + ref + "?" : "Open " + ref}
            onClick={open}
          >
            {ref}
          </button>
        );
      })}
    </>
  );
}

export function RichNodes({ nodes }: { readonly nodes: readonly RichNode[] }) {
  return (
    <>
      {nodes.map((node, index) => {
        if (node.kind === "code") return <code key={index}>{node.value}</code>;
        if (node.kind === "bold") {
          return (
            <b key={index}>
              <LinkedText text={node.value} />
            </b>
          );
        }
        return <LinkedText key={index} text={node.value} />;
      })}
    </>
  );
}

export function RichText({ text }: { readonly text: string }) {
  return <RichNodes nodes={parseRich(text)} />;
}
