# ADR-003: One CloudFormation template deploys the infrastructure

Status: Accepted

The limiter needs a table, Lambda functions, IAM policies and alarms. The package ships one
CloudFormation template for them. `zae-limiter deploy` creates the stack from it, and so does
`Repository.open()` when the table does not exist. CloudFormation is part of AWS, so users install
no other tool. When the creation of a stack fails, CloudFormation removes what it had created. A
team that deploys in its own way can print the template with `zae-limiter cfn-template`.

## Considered Options

- **AWS calls from Python.** A failure part way leaves resources behind, and someone has to find and
  delete each one.
- **CDK.** It needs Node.js.
- **Terraform.** Users would have to install it.

## Consequences

- Deleting the stack fails while the bucket with archived audit events holds any object.
- A deployment takes longer than direct AWS calls would. LocalStack's CloudFormation can lag behind
  that of AWS.
