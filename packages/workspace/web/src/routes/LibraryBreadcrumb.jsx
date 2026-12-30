import { Link } from "react-router";
import { useTranslation } from "../i18n";

export function LibraryBreadcrumb({ parents, current }) {
  const { t } = useTranslation();
  return <nav className="catalogBreadcrumb" aria-label={t("space.breadcrumb")}>
    <ol>
      {parents.map(parent => <li key={parent.to.pathname || parent.to}>
        <Link to={parent.to}>{parent.label}</Link><span className="catalogBreadcrumbSeparator" aria-hidden="true">/</span>
      </li>)}
      <li className="catalogBreadcrumbCurrent">
        {parents.length ? <span aria-current="page">{current}</span> : <h1 aria-current="page">{current}</h1>}
      </li>
    </ol>
  </nav>;
}
