const productName = 'iBuild'
export const workbenchLabel = productName + ' 工作台'

export default function Brand({ workshop }: { workshop?: boolean }) {
  return <div className="brand">
    <svg width="33" height="36" viewBox="0 0 36 38" aria-hidden="true">
      <path d="M18 1 33 9.5 18 18 3 9.5Z" fill="#f1b130"/>
      <path d="M2 12 16.5 20.3V37L2 28.7Z" fill="#11af9d"/>
      <path d="M34 12 19.5 20.3V37L34 28.7Z" fill="#087366"/>
    </svg>
    {workshop ? 'BeeOS' : productName}
  </div>
}
