import { motion } from "@centaeris/ui/motion-react";
import { Check, CircleDashed } from "lucide-react";
import { memo } from "react";
import { useTranslation } from "../i18n";
import type { TaskPlan } from "./taskPlan";

export const TranscriptTaskPlan = memo(function TranscriptTaskPlan({ taskPlan, previous, active }: {
  taskPlan: TaskPlan; previous: boolean; active: boolean;
}) {
  const { t } = useTranslation();
  const label = previous ? t("taskPlan.previous") : t("taskPlan.title");
  return <motion.section className="workspaceTaskPlan" aria-label={label} aria-live="polite"
    exit={{ opacity: 0, height: 0, paddingBlock: 0, marginBottom: -12, transition: { duration: 0.12 } }}>
    {previous && <p>{label}</p>}
    {taskPlan.explanation && <p>{taskPlan.explanation}</p>}
    <ol>
      {taskPlan.plan.map(({ step, status }, index) => (
        <li key={index} data-status={status} aria-current={active && status === "in_progress" ? "step" : undefined}>
          {status === "completed" ? <Check aria-hidden="true" /> : status === "pending"
            ? <CircleDashed aria-hidden="true" /> : (
              <svg aria-hidden="true" viewBox="0 0 14 14" fill="none" stroke="currentColor" strokeWidth="1.4">
                <circle cx="7" cy="7" r="5.5" opacity=".4" />
                <circle cx="7" cy="7" r="5.5" strokeDasharray="11 24" strokeLinecap="round" />
              </svg>
            )}
          <span>
            <span className="srOnly">{status === "completed" ? t("taskPlan.completed")
              : status === "pending" ? t("taskPlan.pending") : t("taskPlan.inProgress")} </span>
            {step}
          </span>
        </li>
      ))}
    </ol>
  </motion.section>;
});
