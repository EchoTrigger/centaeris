import { ArrowLeft } from "lucide-react";
import type { Ref } from "react";
import "../catalog.css";

type Props = {
  label: string;
  onClick: () => void;
  disabled?: boolean;
  ref?: Ref<HTMLButtonElement>;
};

export function SettingsBack({ label, onClick, disabled, ref }: Props) {
  return <button type="button" ref={ref} className="catalogBack settingsBack" onClick={onClick} disabled={disabled}>
    <ArrowLeft aria-hidden="true" /><span>{label}</span>
  </button>;
}
