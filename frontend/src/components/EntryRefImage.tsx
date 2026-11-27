import { useRef, useState } from "react";

import type { RefImage } from "../api/types";
import { useProjects } from "../store/projects";
import { CloseIcon, RefImageIcon } from "./Icons";
import { t } from "../uiText";

/**
 * Reference image slot on a library entry (character, variant, or setting).
 *
 * Kept intentionally minimal: no mode picker and no strength slider. Binding a
 * picture to a character, an outfit variant, or a style/scene setting already
 * tells the backend how to send it to NovelAI V5.
 */
export function EntryRefImage({
  kind,
  id,
  refImage,
  folderId,
  characterId,
  convId,
  readOnly,
  compact,
}: {
  kind: "setting" | "character" | "variant";
  id: string;
  refImage?: RefImage | null;
  folderId?: string;
  characterId?: string;
  convId?: string;
  readOnly?: boolean;
  compact?: boolean;
}) {
  const uploadEntryRefImage = useProjects((s) => s.uploadEntryRefImage);
  const removeEntryRefImage = useProjects((s) => s.removeEntryRefImage);
  const inputRef = useRef<HTMLInputElement>(null);
  const [busy, setBusy] = useState(false);

  if (readOnly && !refImage) return null;

  async function onPick(file: File | undefined) {
    if (!file || busy) return;
    setBusy(true);
    try {
      await uploadEntryRefImage(kind, id, file, { folderId, characterId, convId });
    } finally {
      setBusy(false);
    }
  }

  async function onRemove() {
    if (busy) return;
    setBusy(true);
    try {
      await removeEntryRefImage(kind, id, { folderId, characterId, convId });
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className={`entry-ref${compact ? " compact" : ""}`}>
      <input
        ref={inputRef}
        type="file"
        accept="image/*"
        hidden
        onChange={(e) => {
          void onPick(e.target.files?.[0]);
          e.target.value = "";
        }}
      />
      {refImage ? (
        <div className="entry-ref-set">
          <a
            href={refImage.url}
            target="_blank"
            rel="noreferrer"
            className="entry-ref-thumb"
            title={t.refImage}
          >
            <img src={refImage.thumb_url} alt={t.refImage} loading="lazy" />
          </a>
          {!readOnly && (
            <div className="entry-ref-actions">
              <button
                type="button"
                className="entry-ref-btn"
                disabled={busy}
                onClick={() => inputRef.current?.click()}
              >
                {t.replaceRefImage}
              </button>
              <button
                type="button"
                className="icon-btn danger"
                disabled={busy}
                aria-label={t.removeRefImage}
                title={t.removeRefImage}
                onClick={() => void onRemove()}
              >
                <CloseIcon size={13} />
              </button>
            </div>
          )}
        </div>
      ) : (
        <button
          type="button"
          className="entry-ref-upload"
          disabled={busy}
          onClick={() => inputRef.current?.click()}
        >
          <RefImageIcon size={13} />
          {t.uploadRefImage}
        </button>
      )}
    </div>
  );
}
