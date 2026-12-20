//! Opt-in request diagnostics. Never retain request bodies, keys, or messages.
use aws_sdk_dynamodb::{
    config::{
        ConfigBag, Intercept, RuntimeComponents,
        interceptors::AfterDeserializationInterceptorContextRef,
    },
    operation::update_item::UpdateItemError,
};
use aws_smithy_runtime_api::client::orchestrator::Metadata;
use std::sync::{Arc, Mutex};

type Calls = Vec<(String, Option<String>)>;

#[derive(Debug, Clone, Default)]
pub struct Trace(Arc<Mutex<Option<Calls>>>);

impl Trace {
    pub fn record(&self, enabled: bool) -> Calls {
        std::mem::replace(&mut *self.0.lock().unwrap(), enabled.then(Vec::new)).unwrap_or_default()
    }
}

impl Intercept for Trace {
    fn name(&self) -> &'static str {
        "DynamoDBOperationTrace"
    }

    fn read_after_deserialization(
        &self,
        context: &AfterDeserializationInterceptorContextRef<'_>,
        _: &RuntimeComponents,
        cfg: &mut ConfigBag,
    ) -> Result<(), Box<dyn std::error::Error + Send + Sync>> {
        let mut trace = self.0.lock().unwrap();
        if let Some(calls) = trace.as_mut() {
            let op = cfg.load::<Metadata>().map_or("unknown", |m| m.name());
            let mut name = String::new();
            for c in op.chars() {
                if c.is_ascii_uppercase() && !name.is_empty() {
                    name.push('_');
                }
                name.push(c.to_ascii_lowercase());
            }
            let error = context.output_or_error().err().map(|e| {
                e.as_operation_error()
                    .and_then(|err| err.downcast_ref::<UpdateItemError>())
                    .and_then(|err| err.meta().code())
                    .unwrap_or("unknown")
                    .to_owned()
            });
            calls.push((name, error));
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn cloned_sdk_interceptors_share_only_the_active_recording() {
        let trace = Trace::default();
        let interceptor = trace.clone();
        assert_eq!(interceptor.name(), "DynamoDBOperationTrace");
        assert!(trace.record(true).is_empty());
        let call = (
            "update_item".to_owned(),
            Some("TransactionConflictException".to_owned()),
        );
        interceptor
            .0
            .lock()
            .unwrap()
            .as_mut()
            .unwrap()
            .push(call.clone());
        assert_eq!(trace.record(false), vec![call]);
        assert!(interceptor.0.lock().unwrap().is_none());
        assert!(trace.record(true).is_empty());
    }
}
