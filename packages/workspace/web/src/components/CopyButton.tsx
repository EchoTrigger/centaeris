import { useState } from "react";
import { useTranslation } from "../i18n";

export function CopyButton({ value, label }: { value: string; label: string }) {
  const { t } = useTranslation();
  const [status, setStatus] = useState("");

  async function copy() {
    try {
      await navigator.clipboard.writeText(value);
      setStatus("developer.copied");
    } catch {
      setStatus("developer.copyFailed");
    }
  }

  return <span className="developerCopy">
    <button type="button" className="secondary" onClick={() => void copy()}>{label}</button>
    <span role="status">{status ? t(status) : ""}</span>
  </span>;
}
