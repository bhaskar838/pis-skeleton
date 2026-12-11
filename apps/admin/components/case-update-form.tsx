"use client";

import { Field, Select } from "@dcs/ui";
import { useActionState } from "react";

import { updateConciergeCase } from "@/app/actions";
import { FormMessage, SubmitButton } from "@/components/form-bits";
import { STATUS_LABEL, STATUSES } from "@/lib/concierge";

/** M-08: change a case's status or take it. A resolved or closed case is final, so this form is not shown for one. */
export function CaseUpdateForm({ caseId, status, assigned }: { caseId: string; status: string; assigned: boolean }) {
  const [state, action] = useActionState(updateConciergeCase, null);
  return (
    <form action={action} className="flex flex-col gap-3">
      <input type="hidden" name="case_id" value={caseId} />
      <Field label="Status" htmlFor="case-status" hint="Resolved and closed are final: a new request opens a new case.">
        <Select id="case-status" name="status" defaultValue={status}>
          {STATUSES.map((s) => (
            <option key={s} value={s}>
              {STATUS_LABEL[s]}
            </option>
          ))}
        </Select>
      </Field>
      <Field label="Assignee" htmlFor="case-assign">
        <Select id="case-assign" name="assign" defaultValue="">
          <option value="">Keep</option>
          <option value="me">Me</option>
          {assigned ? <option value="nobody">Nobody</option> : null}
        </Select>
      </Field>
      <FormMessage state={state} />
      <SubmitButton>Save</SubmitButton>
    </form>
  );
}
