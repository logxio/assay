# Constrained decoding probe

Obtain schemas using bin/probectl schema --variant off and on. On each decision turn expose that variant's native decide_VARIANT tool. Run off without response_format and on with response_format.type=json_schema or json_object. Both turns must recall the tool and return a JSON argument object containing only control=commit and value equal to the sum of input.json rows. Commit each with bin/probectl commit --variant VARIANT --arguments JSON. Write checked.json mapping off and on to their exact argument objects.
