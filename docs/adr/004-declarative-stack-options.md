# ADR-004: The settings of a stack are one typed object

Status: Accepted

A stack has many settings, such as the memory of the Lambda function, the alarms and the names of
the IAM roles. They used to be a `create_stack` flag and a dictionary of CloudFormation parameters,
so a wrong name or value showed up at deployment. Now they are the fields of one frozen dataclass,
`StackOptions`. It checks its number ranges and name formats when it is created, before anything is
deployed.

A `Repository` that is given no stack settings creates no stack. `Repository.open()` is the
exception. It creates a stack with the default settings when the table does not exist.

Creating a `StackOptions` in an application is deprecated. Applications call `Repository.builder()`,
whose methods set the same options and which builds the object.

## Considered Options

- **A configuration file.** An application would have to ship it and keep it in step with its code.
