pipeline {
    agent any

    options {
        timestamps()
        buildDiscarder(logRotator(numToKeepStr: '20'))
    }

    parameters {
        string(name: 'RASPI_HOST', defaultValue: '192.168.1.2', description: 'Raspberry Pi management IP')
        string(name: 'RASPI_INTERFACE', defaultValue: 'eth0', description: 'Interface to validate, for example eth0 or wlan0')
        string(name: 'SSH_CREDENTIAL_ID', defaultValue: 'raspberry_ssh_key', description: 'Jenkins SSH private key credential ID')
        string(name: 'SAMPLE_SECONDS', defaultValue: '5', description: 'Seconds between baseline and final counter capture')
        string(name: 'RX_ERRORS_MAX_DELTA', defaultValue: '0', description: 'Allowed increase in RX errors')
        string(name: 'RX_DROPPED_MAX_DELTA', defaultValue: '0', description: 'Allowed increase in RX dropped')
        string(name: 'RX_OVERRUNS_MAX_DELTA', defaultValue: '0', description: 'Allowed increase in RX overruns')
        string(name: 'RX_FRAME_MAX_DELTA', defaultValue: '0', description: 'Allowed increase in RX frame errors')
    }

    stages {
        stage('Checkout from GitHub') {
            steps {
                checkout scm
            }
        }

        stage('Show Jenkins Agent Info') {
            steps {
                script {
                    if (isUnix()) {
                        sh '''
                            echo "Workspace: $WORKSPACE"
                            whoami
                            uname -a
                            python3 --version || python --version
                        '''
                    } else {
                        bat '''
                            echo Workspace: %WORKSPACE%
                            whoami
                            ver
                            python --version
                        '''
                    }
                }
            }
        }

        stage('Install Python Dependencies') {
            steps {
                script {
                    if (isUnix()) {
                        sh '''
                            set -e
                            python3 -m venv .venv || python -m venv .venv
                            . .venv/bin/activate
                            python -m pip install --upgrade pip
                            pip install -r requirements.txt
                        '''
                    } else {
                        bat '''
                            if not exist .venv python -m venv .venv
                            call .venv\\Scripts\\activate.bat
                            python -m pip install --upgrade pip
                            pip install -r requirements.txt
                        '''
                    }
                }
            }
        }

        stage('Run Raspberry Pi Network Health Tests') {
            steps {
                withCredentials([
                    sshUserPrivateKey(
                        credentialsId: "${params.SSH_CREDENTIAL_ID}",
                        keyFileVariable: 'SSH_KEY_FILE',
                        usernameVariable: 'SSH_USER'
                    )
                ]) {
                    script {
                        if (isUnix()) {
                            sh '''
                                set -e
                                . .venv/bin/activate
                                python tests/raspi_network_health.py \
                                  --host "${RASPI_HOST}" \
                                  --user "${SSH_USER}" \
                                  --key "${SSH_KEY_FILE}" \
                                  --interface "${RASPI_INTERFACE}" \
                                  --sample-seconds "${SAMPLE_SECONDS}" \
                                  --rx-errors-max-delta "${RX_ERRORS_MAX_DELTA}" \
                                  --rx-dropped-max-delta "${RX_DROPPED_MAX_DELTA}" \
                                  --rx-overruns-max-delta "${RX_OVERRUNS_MAX_DELTA}" \
                                  --rx-frame-max-delta "${RX_FRAME_MAX_DELTA}"
                            '''
                        } else {
                            bat '''
                                call .venv\\Scripts\\activate.bat
                                python tests\\raspi_network_health.py ^
                                  --host "%RASPI_HOST%" ^
                                  --user "%SSH_USER%" ^
                                  --key "%SSH_KEY_FILE%" ^
                                  --interface "%RASPI_INTERFACE%" ^
                                  --sample-seconds "%SAMPLE_SECONDS%" ^
                                  --rx-errors-max-delta "%RX_ERRORS_MAX_DELTA%" ^
                                  --rx-dropped-max-delta "%RX_DROPPED_MAX_DELTA%" ^
                                  --rx-overruns-max-delta "%RX_OVERRUNS_MAX_DELTA%" ^
                                  --rx-frame-max-delta "%RX_FRAME_MAX_DELTA%"
                            '''
                        }
                    }
                }
            }
        }
    }

    post {
        always {
            junit allowEmptyResults: true, testResults: 'reports/junit_*.xml'
            archiveArtifacts allowEmptyArchive: true, artifacts: 'reports/**'
            publishHTML(target: [
                allowMissing: true,
                alwaysLinkToLastBuild: true,
                keepAll: true,
                reportDir: 'reports',
                reportFiles: 'raspi_network_health_report.html',
                reportName: 'Raspberry Pi Network Health Report'
            ])
        }
    }
}
