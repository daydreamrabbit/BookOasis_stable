target "base" {
  context    = "."
  dockerfile = "Dockerfile"
  target     = "base"
  args       = { INCLUDE_MARIADB_DRIVER = "0" }
}

group "default" {
  targets = ["app"]
}

target "app" {
  context    = "."
  dockerfile = "deploy/Dockerfile"
  tags       = ["kiwiki:local"]
  contexts  = { kiwiki-base = "target:base" }
  args      = { KIWIKI_BASE_IMAGE = "kiwiki-base" }
}
