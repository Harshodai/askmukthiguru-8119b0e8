import { cn } from "@/lib/utils"
import { GoldenOrbLoader } from "@/components/common/BrandedSpinner"

type SpinnerProps = {
  className?: string
}

function Spinner({ className }: SpinnerProps) {
  return (
    <GoldenOrbLoader
      size="sm"
      className={cn("size-4", className)}
    />
  )
}

export { Spinner }
