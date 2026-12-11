local uspp = require "uspp_objects"
-- Application startup configures the runtime once; see generated-bindings.md.
local project = uspp.Project.open(arg[1])
project.layers[0].name = "Retouched"
project:save(arg[2])
project:close()
