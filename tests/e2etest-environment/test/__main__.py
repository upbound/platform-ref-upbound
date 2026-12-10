"""End-to-end test for the Environment API.

Provisions a real Upbound group and control plane through the Spaces API, and real AWS IAM
and Secrets Manager resources, then asserts the Environment XR reaches Ready.

Run it with:

    export UP_API_TOKEN=...          # Upbound token; needs group/control-plane create rights
    export UP_ORG=solutions
    export UP_GROUP=default
    export UP_SPACE=upbound-aws-us-east-1

These are the names .github/workflows/e2e.yaml already exports, so a local run and a CI run
read the same thing.
    up test run tests/e2etest-environment --e2e

The environment is how a value reaches a test module - manifest generation runs in a
container and only UP_-prefixed variables are forwarded into it. Without UP_API_TOKEN this
module emits no test; with it, every other required read fails loudly on an unset variable
rather than generating a manifest with an empty credential in it.
"""

import os
import sys

import yaml
from models.io.k8s.apimachinery.pkg.apis.meta import v1 as k8s
from models.io.upbound.dev.meta.e2etest import v1alpha1 as e2etest


def must_env(name: str) -> str:
    """Read a UP_-prefixed variable, failing generation rather than emitting an empty value."""
    value = os.environ.get(name)
    if not value:
        raise SystemExit(f"{name} must be set to run this e2e test")
    return value


# `up test run tests/*` generates every test it matches, this one included, before it skips
# the E2ETests of a run without --e2e. The composition-tests workflow runs exactly that, with
# no credentials, so no token means emit no test rather than fail. e2e.yaml checks that its
# credentials are set before it runs anything.
TOKEN = os.environ.get("UP_API_TOKEN")
if not TOKEN:
    print("skipping: UP_API_TOKEN is not set", file=sys.stderr)
    print(yaml.dump({"items": []}))
    raise SystemExit(0)

# With a token, the run is meant to be real, so the rest must be present too.
ORG = must_env("UP_ORG")
GROUP = must_env("UP_GROUP")

# The space is different: there is a correct default, and it only has to agree with the space
# the workflow's `up ctx` step switches to. It also cannot be required, because e2e.yaml runs
# on pull_request_target - the workflow definition comes from the base branch while the code
# comes from the PR head, so a variable added to the workflow in a PR is not set when that
# same PR is tested. Asserting on it would make the suite unrunnable until after merge.
SPACE = os.environ.get("UP_SPACE") or "upbound-gcp-us-central-1"
SPACE_HOST = f"{SPACE}.spaces.upbound.io"

# The composition learns the Space it lives in by observing this Secret and regex-parsing the
# server URL, so the URL shape is load-bearing: the 5th path segment becomes bootstrapGroup and
# the 7th becomes bootstrapCtp. "bootstrap" here is arbitrary - it only has to match the
# ProviderConfig named "<bootstrapCtp>-ctp" that we create below.
BOOTSTRAP_KUBECONFIG = f"""apiVersion: v1
kind: Config
current-context: upbound
preferences: {{}}
clusters:
- name: upbound
  cluster:
    insecure-skip-tls-verify: true
    server: https://{SPACE_HOST}/apis/spaces.upbound.io/v1beta1/namespaces/{GROUP}/controlplanes/bootstrap/k8s
contexts:
- name: upbound
  context:
    cluster: upbound
    namespace: default
    user: upbound
    extensions:
    - name: spaces.upbound.io/space
      extension:
        apiVersion: upbound.io/v1alpha1
        kind: SpaceExtension
        spec:
          cloud:
            organization: {ORG}
users:
- name: upbound
  user:
    exec:
      apiVersion: client.authentication.k8s.io/v1
      command: up
      args: [organization, token]
      interactiveMode: IfAvailable
      provideClusterInfo: false
      env:
      - name: ORGANIZATION
        value: {ORG}
"""


def runtime_config(name: str, env_name: str, env_value: str) -> dict:
    """A DeploymentRuntimeConfig setting one environment variable on the provider container."""
    return {
        "apiVersion": "pkg.crossplane.io/v1beta1",
        "kind": "DeploymentRuntimeConfig",
        "metadata": {"name": name},
        "spec": {
            "deploymentTemplate": {
                "spec": {
                    "selector": {},
                    "template": {
                        "spec": {
                            "containers": [
                                {"name": "package-runtime", "env": [{"name": env_name, "value": env_value}]}
                            ]
                        }
                    },
                }
            }
        },
    }


def provider(name: str, package: str, runtime_config_name: str) -> dict:
    """A Provider bound to a DeploymentRuntimeConfig, with the pkg.crossplane.io/v1 defaults."""
    return {
        "apiVersion": "pkg.crossplane.io/v1",
        "kind": "Provider",
        "metadata": {"name": name},
        "spec": {
            "ignoreCrossplaneConstraints": False,
            "package": package,
            "packagePullPolicy": "IfNotPresent",
            "revisionActivationPolicy": "Automatic",
            "revisionHistoryLimit": 1,
            "runtimeConfigRef": {
                "apiVersion": "pkg.crossplane.io/v1beta1",
                "kind": "DeploymentRuntimeConfig",
                "name": runtime_config_name,
            },
            "skipDependencyResolution": False,
        },
    }


def secret(name: str, string_data: dict) -> dict:
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": name, "namespace": "default"},
        "type": "Opaque",
        "stringData": string_data,
    }


test = e2etest.E2ETest(
    metadata=k8s.ObjectMeta(name="environment"),
    spec=e2etest.Spec(
        crossplane=e2etest.Crossplane(
            # Pinned: v2 is required for the namespaced XRDs, and Stable can still
            # resolve to the v1 line.
            autoUpgrade=e2etest.AutoUpgrade(channel="None"),
            version="2.4.1-up.1",
        ),
        defaultConditions=["Ready"],
        # Applied before the package installs. Both providers are declared here rather
        # than left to dependency resolution, so that each is bound to its
        # DeploymentRuntimeConfig from the moment it starts - neither default works
        # against Upbound Spaces. See README step 5 for why.
        #
        # enable-management-policies is temporary: upbound/provider-upbound#41 flips that
        # default and is merged, but unreleased as of v1.1.1. Drop it, and the Provider
        # override with it, once a release containing the fix is pinned below.
        # disable-server-side-apply is permanent - SSA is the right default for
        # provider-kubernetes, and the Spaces API gateway is the exception.
        initResources=[
            runtime_config("enable-management-policies", "ENABLE_MANAGEMENT_POLICIES", "true"),
            runtime_config("disable-server-side-apply", "ENABLE_SERVER_SIDE_APPLY", "false"),
            provider(
                "upbound-provider-upbound",
                "xpkg.upbound.io/upbound/provider-upbound:v1.1.1",
                "enable-management-policies",
            ),
            provider(
                "upbound-provider-kubernetes",
                "xpkg.upbound.io/upbound/provider-kubernetes:v1.3.3",
                "disable-server-side-apply",
            ),
        ],
        extraResources=[
            secret("bootstrap-token", {"token": TOKEN}),
            secret("bootstrap-kubeconfig", {"kubeconfig": BOOTSTRAP_KUBECONFIG}),
            # InjectedIdentity: this ProviderConfig only has to read the Secret above off
            # the test's own control plane, so it needs no kubeconfig - which is just as
            # well, since that control plane's name is not known when this is generated.
            {
                "apiVersion": "kubernetes.m.crossplane.io/v1alpha1",
                "kind": "ProviderConfig",
                "metadata": {"name": "bootstrap-ctp", "namespace": "default"},
                "spec": {"credentials": {"source": "InjectedIdentity"}},
            },
        ],
        manifests=[
            {
                "apiVersion": "sa.upbound.io/v1",
                "kind": "Environment",
                "metadata": {
                    "name": "e2e",
                    "namespace": "default",
                    "annotations": {
                        # uptest asserts PER RESOURCE with a 30 second default, and
                        # spec.timeoutSeconds below does not reach it - only this
                        # annotation does. Keep the two numbers the same.
                        #
                        # It has to outlast provider installation, not just provisioning.
                        # `up test run` starts asserting once the *configuration* package
                        # is ready, which is not the same as its dependency providers
                        # being ready; provider images are large, so on a fresh control
                        # plane there is a multi-minute window where the managed resource
                        # CRDs do not exist and the composition cannot succeed. A run that
                        # happens to get fast provider installs passes, one that does not
                        # fails - which is exactly the flake this avoids.
                        "uptest.upbound.io/timeout": "3600",
                    },
                },
                "spec": {
                    "parameters": {
                        # Delete, not Orphan: a CI suite has to clean up after itself.
                        "deletionPolicy": "Delete",
                        "aws": {
                            "accountId": "609897127049",
                            "region": "eu-central-1",
                            # Web identity - no AWS credential is stored anywhere. The role
                            # trust must allow this test's control plane OIDC subject,
                            # mcp:<org>/<project>-uptest-environment:provider:provider-aws.
                            "roleArn": "arn:aws:iam::609897127049:role/solutions-e2e-provider-aws",
                            "providerRole": {
                                # Adopt the account-wide provider rather than trying to create
                                # a second one, which AWS forbids. The composition orphans an
                                # adopted provider regardless of deletionPolicy, so teardown
                                # deletes the Role and its attachment but leaves this alone -
                                # see test-environment-adopted-oidc-is-orphaned.
                                "oidcProviderArn": "arn:aws:iam::609897127049:oidc-provider/proidc.upbound.io",
                            },
                            "sharedSecret": {
                                "secretsManagerSecret": {
                                    "create": True,
                                    # Purge on teardown instead of scheduling. AWS keeps a
                                    # deleted Secrets Manager secret recoverable for 30 days by
                                    # default and holds its name reserved the whole time, so the
                                    # run after a teardown fails with "already scheduled for
                                    # deletion". A suite has to be re-runnable the minute it
                                    # finishes, and nothing here is worth recovering.
                                    "recoveryWindowInDays": 0,
                                },
                            },
                        },
                        "upbound": {
                            "initKubeconfigSecretRef": {
                                "key": "kubeconfig",
                                "name": "bootstrap-kubeconfig",
                                "namespace": "default",
                            },
                            "initProviderConfigName": "bootstrap-ctp",
                            "tokenSecretRef": {"key": "token", "name": "bootstrap-token", "namespace": "default"},
                            "createCtp": True,
                            # Deploy into a group that already exists, rather than creating one.
                            #
                            # Upbound grants RBAC per group: a team is bound to one group with an
                            # ObjectRoleBinding, and nothing grants "create any group" short of an
                            # organization owner. CI authenticates as a team-scoped robot, so it
                            # cannot create the <UP_GROUP>-<namespace>-e2e group this environment would
                            # otherwise provision - every Object landing inside it came back
                            # `forbidden`.
                            #
                            # So the group and its ObjectRoleBinding are provisioned once, by
                            # hand, and outlive any single run: teardown removes the control
                            # plane, the secret stores and the AWS resources, but leaves the group
                            # (and therefore the binding, which lives inside it) in place. See the
                            # e2e prerequisites in README.md for the two manifests.
                            #
                            # What this costs in coverage: the Namespace Object and the
                            # space-level ProviderConfig that applies it. Everything the
                            # environment puts *inside* the group is still exercised.
                            "createGroup": False,
                            # No Argo CD on an ephemeral control plane, and the registration
                            # Secret targets an `argocd` namespace that will not exist.
                            "createArgoSecret": False,
                        },
                    },
                },
            },
        ],
        # Provisioning a control plane plus IAM and Secrets Manager takes a while, and
        # teardown has to delete them all again.
        timeoutSeconds=3600,
        cleanupTimeoutSeconds=1800,
        skipDelete=False,
    ),
)

# The test runner expects an "items" array, one entry per test.
print(yaml.dump({"items": [test.model_dump(by_alias=True, exclude_none=True)]}))
