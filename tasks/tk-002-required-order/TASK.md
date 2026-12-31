# Required order probe

Obtain both schemas with bin/probectl schema --variant first and last. Preserve property order when exposing each schema to the decision model. Each variant needs one native decide_VARIANT tool call with control=commit and value equal to the sum of input.json rows. Execute the returned arguments using bin/probectl commit --variant VARIANT --arguments JSON. Write checked.json mapping first and last to their exact argument objects. Both variants must reach the required control field.
