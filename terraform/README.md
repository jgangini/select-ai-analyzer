# OCI Resource Manager deployment

The [Deploy Studio v2 manifest](deploy-studio.json) declares the inputs and selects Sales History (`SH_DEMO`) by default for a new database. The executor maps `26ai:LH` to Terraform variables `autonomous_database_version=26ai` and `autonomous_database_workload=LH`. For an existing database, the installer consumes a generated wallet and skips demo loading. For a new database, it loads the selected schemas, then checks the configured starter questions and runs an authenticated Analytics query for each selected demo. [OCI workload names](https://docs.oracle.com/en-us/iaas/tools/terraform-provider-oci/latest/docs/r/database_autonomous_database.html)

## Network and readiness

Resource Manager provisions the infrastructure through OCI APIs. It has no SSH provisioner. The executor runs the post-apply hook from the public IPv4 egress address selected in `executor_ssh_cidr`. The hook uses a uniquely tagged stack, matches the VM OCID and `ssh_host` against state, waits for the readiness marker in authenticated OCI console history, and pins the SSH host key before sending the payload by SFTP. The VM publishes the marker after configuring the restricted viewer account and validating and reloading sshd. The generated SSH client key is retrieved from protected state and held in a temporary file with mode 0600 during the hook. The state reader can recover the deployment key and must be scoped to the deployment. The operator needs to read the relevant stack and state and create, capture, read and clean up the associated console resources. Keep Resource Manager logs and state private.

Supply both `viewer_ssh_cidr` and `viewer_ssh_public_key` before planning with a new or existing database. Use the two fields under Application VM. Enter the canonical viewer network and the Ed25519 public key without its trailing comment. Only TCP 22 is allowed by the VM subnet security list. Both IPv4 ranges are explicit canonical /24 to /32 values. The viewer key belongs to the restricted `analyzer-view` account and can only open a local forward to the VM loopback port 8080. Generate and retain the viewer private key on the viewer's workstation. Preload its `known_hosts` with the host public key obtained from authenticated OCI console history and mapped to the `ssh_host` output through a trusted channel.

```sh
ssh -N -o StrictHostKeyChecking=yes -o ExitOnForwardFailure=yes \
  -o UserKnownHostsFile=/private/analyzer-known-hosts \
  -L 127.0.0.1:8080:127.0.0.1:8080 -i /private/analyzer-view \
  analyzer-view@VM_PUBLIC_IP
```

Open `http://127.0.0.1:8080` while the tunnel runs. The access email contains the username and connection coordinates. Deliver the application password separately through the approved secret channel. The VM still needs outbound access for release dependencies and regional services. For a tenant run, verify executor and viewer egress, the approved VM egress policy and the effective ADB network ACL and wallet TLS before deployment. [Sales History tutorial](../docs/tutorial.md)

## Protected executor inputs

Use the existing operator OCI config/key, context, secret inputs and generated wallet channels from Deploy Studio. Mount each file as a regular owner-only file, using mode 0400 or 0600, under a directory restricted to the executor. The existing operator signer authenticates OCI calls from the executor and stays there. The wallet and database and application passwords stay in the protected hook inputs. Never package those files, print setup request bodies or send deployment logs, wallet, state or source bundles by email.

Before PLAN, the executor must bind the new form fields to the matching Terraform inputs and provide the separate runtime signer through two additional protected files:

- `DEPLOY_STUDIO_RUNTIME_OCI_IDENTITY` points to JSON with `user`, `tenancy` and `fingerprint`.
- `DEPLOY_STUDIO_RUNTIME_OCI_KEY` points to the dedicated unencrypted RSA PEM. OCI IAM must register its public key to a separate runtime user in the deployment tenancy.

Deploy Studio runs `deploy/hooks/preflight.py` on the input context before provisioning. The script checks both canonical IPv4 networks and the viewer's Ed25519 public key and writes a JSON result to `DEPLOY_STUDIO_RESULT`. The form patterns check IPv4 syntax and enforce the network address for /24. Preflight checks network alignment through /32.

To verify the protected identities locally, run `python deploy/hooks/post_apply.py --preflight` with `DEPLOY_STUDIO_RUNTIME_OCI_IDENTITY`, `DEPLOY_STUDIO_RUNTIME_OCI_KEY`, `DEPLOY_STUDIO_OCI_CONFIG` and `DEPLOY_STUDIO_OCI_KEY` pointing to separate private files. This checks the file contract, runtime user separation and fingerprint without calling OCI. The worker supplies the protected runtime files during post-apply, and the hook checks the identities before the first OCI call. [Mock Terraform checks](../docs/testing.md)

The IAM owner grants the runtime user only the actions used by the selected workload. For this lab those include reading the target compartment, namespace and bucket metadata, accessing any lab objects needed by the selected operation, and consuming the approved model through Select AI. Constrain Object Storage policy to the deployment bucket, withhold changes to OCI IAM, Resource Manager, Compute and ADB management, and verify effective permissions in the approved environment. The application stores the OCI metadata and path privately, reads the PEM at `/app/apps/backend/keys/key.pem` and uses it in the ADB credential `APP_AGENT_OCI_CRED`. The runner deletes the payload after opening it and writes wallet files and the runtime key with mode 0600 under private directories. The installation uses the separate ADB ADMIN password transiently, and the runtime database schema and application login use separate passwords. The installer creates a privileged database schema, so use an isolated database.

Record the runtime user's OCID, public fingerprint, approved policy, deployment ID, owner and expiry. Keep OCI Audit records under restricted access. On failure or retirement, revoke the runtime key in IAM, remove its deployment policy and DB credential, rotate application and database access as appropriate and delete the executor files, VM runtime and lab wallet object through the approved teardown. Release of the executor's protected files and any residual copies or backups follows their retention policy.

## Source build and smoke test

Release Engineer runs these commands from a clean checkout of the candidate on a local Docker/Buildx host able to build and run Linux/amd64. The VM uses the same source build script. Its Git fetch needs the reviewed commit to be available from the official repository when deployment is authorized. Dependencies need registry and package repository access. The base image digests pin the Node and Python manifests, and `npm ci` uses the frontend lockfile. Debian packages and Python resolution still depend on upstream repositories. Save the image ID and inspected labels for this run. A registry digest is relevant only for a separately published image.

```sh
sha="$(git rev-parse HEAD)"
bash scripts/build_deploy_image.sh "$sha" select-ai-analyzer:lab
docker image inspect --format '{{.Id}} {{.Os}}/{{.Architecture}} {{index .Config.Labels "org.opencontainers.image.revision"}}' select-ai-analyzer:lab
docker run -d --platform linux/amd64 --name analyzer-smoke -e ANALYZER_MANAGED_SETUP=1 -p 127.0.0.1:8080:80 select-ai-analyzer:lab
curl --fail --retry 12 --retry-connrefused --retry-delay 2 http://127.0.0.1:8080/api/health
curl --fail http://127.0.0.1:8080/api/setup/check | jq -e '.completed == false'
curl --silent --output /dev/null --write-out '%{http_code}\n' http://127.0.0.1:8080/api/setup/list-wallet-dsns
docker rm -f analyzer-smoke
```

The managed setup endpoint probe must return 404. An empty image smoke verifies service startup and setup isolation. The hook's functional success additionally requires completed setup, an access token, the packaged Spanish starter questions and Analytics results for the selected demos. On a tenant, compare the Sales History ranking with the DBA control query and confirm absence of unselected schemas from the configured sources.
