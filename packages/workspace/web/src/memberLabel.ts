export function memberLabel(member: { email: string; displayName: string; userId: string }) {
  return member.email || member.displayName || member.userId;
}
