//! Use the same table and namespace as the installed Python wheel.
use aws_sdk_dynamodb::{
    Client, Config,
    config::{Credentials, Region},
};
use zae_limiter::{Error, RateLimiter, Request, Result, blocking};

#[path = "clients/properties.rs"]
mod properties;

fn local_table() -> (Client, String) {
    let endpoint = std::env::var("ZAE_TEST_ENDPOINT").unwrap();
    assert!(endpoint.starts_with("http://127.0.0.1:") || endpoint.starts_with("http://localhost:"));
    let table = std::env::var("ZAE_TEST_TABLE").unwrap();
    let client = Client::from_conf(
        Config::builder()
            .behavior_version_latest()
            .region(Region::new("us-east-1"))
            .credentials_provider(Credentials::new("local", "local", None, None, "test"))
            .endpoint_url(endpoint)
            .build(),
    );
    (client, table)
}

#[test]
#[ignore = "run by crates/python/tests/test_interop.py with a disposable DynamoDB Local table"]
fn public_clients_share_a_python_quota() -> Result<()> {
    let (client, table) = local_table();
    assert!(matches!(
        blocking::RateLimiter::connect(client.clone(), &table, "missing"),
        Err(Error::Invalid(_))
    ));
    let sync = blocking::RateLimiter::connect(client.clone(), &table, "default")?;
    let entity = "public-clients";
    let request = || Request::new("chat", [("session", 3)]);
    // Python already spent one of 32. Duplicate resources must leave 31.
    assert!(matches!(
        sync.acquire_many(entity, vec![request(), request()]),
        Err(Error::Invalid(_))
    ));
    assert_eq!(sync.check(entity, request())?[0].available, 31);
    let mut lease = sync.acquire(entity, request())?;
    lease.release("chat", [("session".into(), 1)].into())?;
    lease.commit()?;
    assert_eq!(sync.raise_shards(entity, "chat")?, 2);
    blocking::block_on(async {
        let limiter = RateLimiter::connect(client, table, "default").await?;
        let mut lease = limiter.acquire(entity, request()).await?;
        lease
            .consume("chat", [("session".into(), 1)].into())
            .await?;
        assert_eq!(limiter.check(entity, request()).await?[0].available, 25);
        lease.rollback().await
    })?;
    assert_eq!(sync.check(entity, request())?[0].available_milli, 29_000);
    Ok(())
}
