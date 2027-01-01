export function memberLabel(member: { email: string; displayName: string; userId: string }) {
  return member.email || member.displayName || member.userId;
}

// Provisioned accounts may share a display name and have no email address.
// Show the stable account ID only where the usual label is ambiguous.
export function withRuleLabels<T extends Parameters<typeof memberLabel>[0]>(members: T[]) {
  const counts = new Map<string, number>();
  for (const member of members) {
    const label = memberLabel(member);
    counts.set(label, (counts.get(label) ?? 0) + 1);
  }
  return members.map(member => {
    const label = memberLabel(member);
    return { ...member, ruleLabel: counts.get(label) === 1 ? label : label + " · " + member.userId };
  });
}
