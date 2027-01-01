provider "oci" {
  region = var.region
}

provider "oci" {
  alias  = "home"
  region = local.home_region
}

provider "oci" {
  alias  = "ai_maintenance"
  region = local.ai_maintenance_region
}
