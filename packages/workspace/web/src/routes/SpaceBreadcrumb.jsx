import { createPortal } from "react-dom";
import { Link } from "react-router";
import { ArrowLeft } from "lucide-react";
import { useTranslation } from "../i18n";

export function SpaceBreadcrumb({ target, parents, current }) {
  const { t } = useTranslation();
  if (!target) return null;
  return createPortal(<nav className="catalogBreadcrumb spaceDetailBreadcrumb" aria-label={t("space.breadcrumb")}>
    <ol>
      {parents.map(parent => <li key={parent.to}>
        <Link to={parent.to} title={parent.label}>
          <ArrowLeft aria-hidden="true" /><span>{parent.label}</span>
        </Link>
        <span className="catalogBreadcrumbSeparator" aria-hidden="true">/</span>
      </li>)}
      <li className="catalogBreadcrumbCurrent"><h1 aria-current="page" title={current}>{current}</h1></li>
    </ol>
  </nav>, target);
}
